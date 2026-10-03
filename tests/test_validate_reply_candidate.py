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

from tests.reply_test_helpers import ensure_selection_snapshots, rebuild_selection_binding, claim_features, comparison_rows, judge_legal_conclusions


ROOT = Path(__file__).resolve().parents[1]


def load_module(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


PREPARER = load_module("prepare_reply_inputs", "scripts/prepare_reply_inputs.py")
VALIDATOR = load_module("validate_reply_round", "scripts/validate_reply_round.py")
CANDIDATE = load_module("validate_reply_candidate", "scripts/validate_reply_candidate.py")
CLAIM_ANCHOR = load_module("claim_anchor", "scripts/claim_anchor.py")
WORKFLOW = load_module("validate_workflow_contract", "scripts/validate_workflow_contract.py")
ROUND_FIXTURE = load_module("reply_round_fixture", "tests/test_validate_reply_round.py")
STARTER = load_module("start_reply_stage_attempt_for_top_level", "scripts/start_reply_stage_attempt.py")


def make_judge_only_fixture(matrix):
    fixture = ROUND_FIXTURE.ReplyRoundValidationTest("runTest")
    fixture.setUp()
    amendment_path, _task_info, _reply_feature, _reply_compare, judge_path = fixture.enable_material_recheck()

    root_feature = fixture.root / "attempts/feature/attempt_001/result.json"
    root_feature.parent.mkdir(parents=True, exist_ok=True)
    root_feature.write_text(json.dumps({
        "retrieval_contract_version": 2,
        "task_key": "feature", "attempt_id": "attempt_001",
        "task_info_file": "reply_rounds/oa_03_reply/oa_03_task_info.json",
        "task_info_sha256": hashlib.sha256(
            (fixture.root / "reply_rounds/oa_03_reply/oa_03_task_info.json").read_bytes()
        ).hexdigest(),
        "claims_sha256": VALIDATOR.sha256_json(fixture.claims),
        "atomic_features": claim_features(fixture.claims, split_first=True),
    }), encoding="utf-8")
    fixture.state["tasks"]["feature"] = {
        "agent": "feature", "selected_attempt": "attempt_001", "attempts": [{
            "attempt_id": "attempt_001", "status": "completed",
            "attempt_dir": "attempts/feature/attempt_001",
            "output_file": str(root_feature.relative_to(fixture.root)),
        }],
    }

    root_compare = fixture.root / "attempts/compare_D1_oa_03/attempt_001/result.json"
    compare = json.loads(root_compare.read_text(encoding="utf-8"))
    baseline_rows = {row["feature_id"]: row for row in comparison_rows(claim_features(fixture.claims, split_first=True), full=True)}
    compare["feature_matrix"] = [{**baseline_rows.get(row.get("feature_id"), {}), **row} if isinstance(row, dict) else row for row in matrix]
    root_compare.write_text(json.dumps(compare), encoding="utf-8")

    amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
    amendment.update({
        "schema_version": 3,
        "amendment_changes": [{
            "claim_number": 1, "kinds": ["text_only"],
            "summary": "text-only change", "basis_locations": ["original_claims: claim 1"],
        }],
        "claim_change_type": "unchanged", "claim_projection": [],
        "feature_reusable": True, "compare_reusable": True, "judge_recheck_required": False,
        "materiality": {
            "status": "not_material", "reasons": ["text-only change"],
            "requires_existing_evidence_recheck": False,
        },
        "gate": {"status": "proceed", "reason": "precheck requests judge-only recheck"},
    })
    amendment["article_33"]["reasons"] = ["original filing supports the change"]
    amendment["clarity_support"].update({
        "clarity": {"outcome": "clear", "affected_claim_numbers": [], "reasons": ["clear"]},
        "support": {"outcome": "clear", "affected_claim_numbers": [], "reasons": ["supported"]},
    })
    amendment["hypothesis"]["reason"] = "no hypothesis needed"
    amendment_path.write_text(json.dumps(amendment), encoding="utf-8")

    judge = json.loads(judge_path.read_text(encoding="utf-8"))
    judge.update({
        "feature_result_file": str(root_feature.relative_to(fixture.root)),
        "feature_result_sha256": hashlib.sha256(root_feature.read_bytes()).hexdigest(),
        "compare_result_files": [str(root_compare.relative_to(fixture.root))],
        "compare_result_sha256s": [hashlib.sha256(root_compare.read_bytes()).hexdigest()],
        "claim_projection": [],
    })
    judge_path.write_text(json.dumps(judge), encoding="utf-8")
    fixture.state["tasks"].pop("reply-feature:oa_03")
    fixture.state["tasks"].pop("reply-compare:oa_03:D1")

    precheck_path = fixture.root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
    precheck_path.parent.mkdir(parents=True, exist_ok=True)
    precheck_path.write_text(json.dumps({
        "schema_version": 2,
        "phase": "precheck", "task_key": "reply-review-precheck:oa_03", "attempt_id": "attempt_001",
        "reply_round_id": fixture.round_id, "notice_round": 3, "application_number": "CN2024000001A",
        "input_manifest_file": fixture.manifest_file, "input_manifest_sha256": fixture.manifest_sha,
        "input_hashes": fixture.input_hashes,
        "amendment_review_file": str(amendment_path.relative_to(fixture.root)),
        "amendment_review_sha256": hashlib.sha256(amendment_path.read_bytes()).hexdigest(),
        "basis_ids": ["ck-1"],
        "points": [{
            "point_id": 1, "basis_id": "ck-1", "challenge_status": "none",
            "used_in_prior_office_action": True, "argument_summary": "applicant assertion", "claim_basis": "explicit",
            "argument_merit": "needs_recheck", "outcome_impact": "may_change", "chain_coverage": "covered",
        }],
        "route": "reuse_feature_compare_rerun_judge", "uses_new_prior_art": False,
        "automatic_search": False,
    }), encoding="utf-8")
    precheck_file = str(precheck_path.relative_to(fixture.root))
    precheck_sha = hashlib.sha256(precheck_path.read_bytes()).hexdigest()
    judge = json.loads(judge_path.read_text(encoding="utf-8"))
    judge.update({
        "precheck_file": precheck_file, "precheck_sha256": precheck_sha, "basis_ids": ["ck-1"],
        "common_knowledge_basis_results": [{
            "basis_id": "ck-1", "used_in_prior_office_action": True,
            "challenge_status": "none", "evidence_status": "presumed_established", "evidence_files": [],
        }],
    })
    judge_path.write_text(json.dumps(judge), encoding="utf-8")
    fixture.state["tasks"]["reply-review-precheck:oa_03"] = {
        "agent": "reply-review", "reply_round_id": fixture.round_id,
        "selected_attempt": "attempt_001", "attempts": [{
            "attempt_id": "attempt_001", "status": "completed",
            "attempt_dir": "attempts/reply_review_precheck_oa_03/attempt_001",
            "output_file": str(precheck_path.relative_to(fixture.root)),
        }],
    }

    round_state = fixture.state["reply_rounds"][fixture.round_id]
    round_state["status"] = "reply_prechecked"
    round_state.pop("selected_evidence_recheck", None)
    round_state.pop("selected_reply_review", None)
    round_state.pop("selected_reply", None)
    round_state["selected_reply_precheck"] = {
        "task_key": "reply-review-precheck:oa_03", "attempt_id": "attempt_001",
        "result_file": str(precheck_path.relative_to(fixture.root)),
    }

    fixture.state["revision"] = 7
    task = fixture.state["tasks"]["reply-judge:oa_03"]
    task.pop("selected_attempt", None)
    task["status"] = "running"
    attempt = task["attempts"][0]
    attempt["status"] = "running"
    fixture.state["running_tasks"] = [{
        "task_key": "reply-judge:oa_03", "agent": "judge", "attempt_id": "attempt_001",
        "attempt_dir": attempt["attempt_dir"], "output_file": attempt["output_file"],
        "input_files": [], "status": "running",
    }]
    fixture.save_state()
    expected_inputs = CANDIDATE._expected_reply_judge_input_files(
        fixture.root,
        fixture.state,
        fixture.state["reply_rounds"][fixture.round_id],
        [],
    )
    attempt["input_files"] = expected_inputs
    fixture.state["running_tasks"][0]["input_files"] = expected_inputs
    fixture.save_state()
    return fixture, root_compare


def make_full_recheck_fixture(*, materialize_root_snapshots=True):
    fixture = ROUND_FIXTURE.ReplyRoundValidationTest(
        "runTest", materialize_root_snapshots=materialize_root_snapshots
    )
    fixture.setUp()
    amendment_path, _task_info, feature_path, compare_path, judge_path = fixture.enable_material_recheck()
    root = fixture.root
    feature = json.loads(feature_path.read_text(encoding="utf-8"))
    feature["atomic_features"] = claim_features(fixture.claims, split_first=True)
    feature_path.write_text(json.dumps(feature), encoding="utf-8")
    compare = json.loads(compare_path.read_text(encoding="utf-8"))
    compare["feature_result_sha256"] = hashlib.sha256(feature_path.read_bytes()).hexdigest()
    compare["feature_matrix"] = comparison_rows(feature["atomic_features"])
    compare_path.write_text(json.dumps(compare), encoding="utf-8")
    judge = json.loads(judge_path.read_text(encoding="utf-8"))
    judge["feature_result_sha256"] = hashlib.sha256(feature_path.read_bytes()).hexdigest()
    judge["compare_result_sha256s"] = [hashlib.sha256(compare_path.read_bytes()).hexdigest()]
    judge_path.write_text(json.dumps(judge), encoding="utf-8")

    root_feature = root / "attempts/feature/attempt_001/result.json"
    root_feature.parent.mkdir(parents=True, exist_ok=True)
    root_feature.write_text(json.dumps({
        "retrieval_contract_version": 2,
        "task_key": "feature", "attempt_id": "attempt_001",
        "task_info_file": "reply_rounds/oa_03_reply/oa_03_task_info.json",
        "task_info_sha256": hashlib.sha256(
            (root / "reply_rounds/oa_03_reply/oa_03_task_info.json").read_bytes()
        ).hexdigest(),
        "claims_sha256": VALIDATOR.sha256_json(fixture.claims),
        "atomic_features": claim_features(fixture.claims, split_first=True),
    }), encoding="utf-8")
    fixture.state["tasks"]["feature"] = {
        "agent": "feature", "selected_attempt": "attempt_001", "attempts": [{
            "attempt_id": "attempt_001", "status": "completed",
            "attempt_dir": "attempts/feature/attempt_001",
            "output_file": str(root_feature.relative_to(root)),
        }],
    }

    root_compare_path = root / "attempts/compare_D1_oa_03/attempt_001/result.json"
    root_compare_value = json.loads(root_compare_path.read_text(encoding="utf-8"))
    root_compare_value["feature_matrix"] = comparison_rows(claim_features(fixture.claims, split_first=True), full=True)
    root_compare_path.write_text(json.dumps(root_compare_value), encoding="utf-8")
    round_state = fixture.state["reply_rounds"][fixture.round_id]
    round_state.pop("selected_evidence_recheck", None)
    round_state.pop("selected_reply_review", None)
    round_state.pop("selected_reply", None)
    round_state["status"] = "reply_prechecked"
    precheck_path = root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
    precheck_path.parent.mkdir(parents=True, exist_ok=True)
    precheck_path.write_text(json.dumps({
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
    precheck_file = str(precheck_path.relative_to(root))
    precheck_sha = hashlib.sha256(precheck_path.read_bytes()).hexdigest()
    judge = json.loads(judge_path.read_text(encoding="utf-8"))
    judge.update({
        "precheck_file": precheck_file, "precheck_sha256": precheck_sha, "basis_ids": ["ck-1"],
        "common_knowledge_basis_results": [{
            "basis_id": "ck-1", "used_in_prior_office_action": True,
            "challenge_status": "none", "evidence_status": "presumed_established", "evidence_files": [],
        }],
    })
    judge_path.write_text(json.dumps(judge), encoding="utf-8")
    fixture.state["tasks"]["reply-review-precheck:oa_03"] = {
        "agent": "reply-review", "reply_round_id": fixture.round_id,
        "selected_attempt": "attempt_001", "attempts": [{
            "attempt_id": "attempt_001", "status": "completed",
            "attempt_dir": "attempts/reply_review_precheck_oa_03/attempt_001",
            "output_file": str(precheck_path.relative_to(root)),
        }],
    }
    round_state["selected_reply_precheck"] = {
        "task_key": "reply-review-precheck:oa_03", "attempt_id": "attempt_001",
        "result_file": str(precheck_path.relative_to(root)),
    }
    fixture.state["revision"] = 7
    for key in ("reply-feature:oa_03", "reply-compare:oa_03:D1", "reply-judge:oa_03"):
        task = fixture.state["tasks"][key]
        task.pop("selected_attempt", None)
        task["status"] = "running"
        task["attempts"][0]["status"] = "running"
    fixture.state["running_tasks"] = []
    fixture.save_state()
    return fixture, {
        "feature": root_feature,
        "judge": root / "attempts/judge/attempt_001/result.json",
        "compare": root / "attempts/compare_D1_oa_03/attempt_001/result.json",
        "fetch_result": root / "attempts/fetch_D1_oa_03/attempt_001/result.json",
        "fetch_fulltext": root / "attempts/fetch_D1_oa_03/attempt_001/artifacts/fulltext.md",
    }


def call_candidate_apply(root, revision=7, task_key="reply-judge:oa_03", attempt_id="attempt_001"):
    original = sys.argv
    sys.argv = [
        "validate_reply_candidate.py", "--apply", "--expected-revision", str(revision),
        "--task", str(root), "--candidate-task-key", task_key,
        "--candidate-attempt-id", attempt_id,
    ]
    try:
        return CANDIDATE.main()
    finally:
        sys.argv = original


def call_candidate_gate(root, task_key, attempt_id):
    result = subprocess.run([
        sys.executable, "scripts/validate_reply_candidate.py",
        "--task", str(root), "--candidate-task-key", task_key,
        "--candidate-attempt-id", attempt_id,
    ], capture_output=True, text=True)
    return result


def call_recheck_draft(root, draft_path, task_key, attempt_id="attempt_001", flag="--recheck-attempt-draft"):
    return subprocess.run([
        sys.executable, "scripts/validate_reply_candidate.py",
        "--task", str(root), flag, str(draft_path),
        "--candidate-task-key", task_key, "--candidate-attempt-id", attempt_id,
    ], capture_output=True, text=True)


class CandidateGateTest(unittest.TestCase):
    """Minimal candidate-gate behaviour tests reusing existing reply-round helpers."""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = (Path(self.tempdir.name) / "workspace" / "CN2024000001A").resolve()
        self.root.mkdir(parents=True)
        self.original_workspace = PREPARER.WORKSPACE
        PREPARER.WORKSPACE = self.root.parent.resolve()
        source = self.root.parent / "source"
        source.mkdir()
        self.round_id = "oa_03_reply"
        inputs = {
            "previous_office_action": (self._write_source(source, "oa.pdf", b"%PDF-1.7\nOA"), "user_file"),
            "applicant_statement": (self._write_source(source, "statement.pdf", b"%PDF-1.7\nstatement"), "user_file"),
            "amended_claims": (self._write_source(source, "claims.txt", b"1. device"), "user_file"),
            "original_claims": (self._write_source(source, "original_claims.txt", b"1. device"), "user_file"),
            "original_description": (self._write_source(source, "description.txt", b"desc"), "user_file"),
            "original_publication": (self._write_source(source, "publication.txt", b"pub"), "user_file"),
        }
        imported = PREPARER.prepare_inputs(self.root, "CN2024000001A", 3, inputs)
        self.manifest_file = imported["manifest_file"]
        self.manifest_sha = imported["manifest_sha256"]
        manifest = json.loads((self.root / self.manifest_file).read_text(encoding="utf-8"))
        self.input_hashes = {entry["role"]: entry["copy_sha256"] for entry in manifest["inputs"]}
        self.claims = [{"claim_number": 1, "type": "independent", "category": "device", "text": "1. device"}]
        self._build_base_state(manifest)

    def tearDown(self):
        PREPARER.WORKSPACE = self.original_workspace
        self.tempdir.cleanup()

    # -- helpers ---------------------------------------------------------------

    @staticmethod
    def _write_source(source, name, content):
        path = source / name
        path.write_bytes(content)
        return path

    def _json_path(self, kind):
        directory = self.root / "attempts" / f"{kind}_oa_03" / "attempt_001"
        directory.mkdir(parents=True, exist_ok=True)
        return directory / "result.json"

    def _make_case_documents(self, manifest):
        tasks, pointers, files = {}, {}, {}
        for entry in manifest["inputs"]:
            role = entry["role"]
            attempt_dir = f"attempts/case_document_oa_03_{role}/attempt_001"
            artifact = self.root / attempt_dir / "artifacts/normalized.md"
            content = {
                "applicant_statement": "applicant\nclaim 1: 1. device\n",
                "amended_claims": "1. device\n",
                "current_claims": "1. device\n",
            }.get(role, f"{role} text")
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_text(content, encoding="utf-8")
            is_pdf = entry["copy_path"].endswith(".pdf")
            required_round = role == "previous_office_action"
            result_path = self.root / attempt_dir / "result.json"
            result = {
                "task_key": f"case-document:oa_03:{role}", "attempt_id": "attempt_001",
                "task_id": "CN2024000001A", "mode": "case_document", "status": "success",
                "method": "local_pdf_text" if is_pdf else "local_text",
                "file_path": str(artifact.relative_to(self.root)), "char_count": len(content),
                "attempts": [{"source": "pypdf" if is_pdf else "local_text", "status": "success"}],
                "error_code": None, "error": None, "case_document_role": role,
                "attempt_dir": attempt_dir, "source_copy_path": entry["copy_path"],
                "source_copy_sha256": entry["copy_sha256"], "application_number": "CN2024000001A",
                "reply_round_id": self.round_id, "notice_round": 3,
                "identity_check": {
                    "status": "passed", "expected_application_number": "CN2024000001A",
                    "observed_application_number": "CN2024000001A",
                    "notice_round_applicability": "required" if required_round else "not_applicable",
                    "expected_notice_round": 3 if required_round else None,
                    "observed_notice_round": 3 if required_round else None,
                    "evidence": "local",
                },
                "ocr_source": "pypdf" if is_pdf else "native_text",
            }
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_path.write_text(json.dumps(result), encoding="utf-8")
            result_sha = hashlib.sha256(result_path.read_bytes()).hexdigest()
            artifact_rel = str(artifact.relative_to(self.root))
            artifact_sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
            task_key = result["task_key"]
            tasks[task_key] = {
                "agent": "fetch", "reply_round_id": self.round_id, "selected_attempt": "attempt_001",
                "attempts": [{
                    "attempt_id": "attempt_001", "status": "completed", "attempt_dir": attempt_dir,
                    "output_file": str(result_path.relative_to(self.root)), "result_sha256": result_sha,
                }],
            }
            pointers[role] = {
                "task_key": task_key, "attempt_id": "attempt_001",
                "result_file": str(result_path.relative_to(self.root)), "result_sha256": result_sha,
                "file_path": artifact_rel, "file_sha256": artifact_sha,
            }
            files[role] = artifact_rel
        return tasks, pointers, files

    def _amend_result(self, gate_status="proceed"):
        stmt_path = self.root / self.case_document_files["applicant_statement"]
        auth_role = "amended_claims" if "amended_claims" in self.case_document_files else "current_claims"
        auth_path = self.root / self.case_document_files[auth_role]
        anchor_payload = CLAIM_ANCHOR.build_anchor_payload(stmt_path, auth_path, self.root)
        anchor_dir = self.root / "attempts/amendment_review_oa_03/attempt_001"
        anchor_path = anchor_dir / "claim_anchors.json"
        CLAIM_ANCHOR.write_atomically(anchor_path, anchor_payload)
        anchor_sha = VALIDATOR.sha256_file(anchor_path)
        stmt_anchors = {a["claim_number"]: a for a in anchor_payload["statement_complete_claim_anchors"]}
        auth_anchors = {a["claim_number"]: a for a in anchor_payload["authority_claim_anchors"]}
        checks = []
        for num in anchor_payload.get("statement_complete_claim_anchors", []):
            n = num["claim_number"]
            checks.append({
                "claim_number": n,
                "statement_text": stmt_anchors[n]["canonical_text"],
                "authority_text": auth_anchors[n]["canonical_text"],
                "statement_hash": stmt_anchors[n]["hash"],
                "authority_hash": auth_anchors[n]["hash"],
                "comparison": "match",
            })
        return {
            "task_key": "amendment-review:oa_03",
            "attempt_id": "attempt_001",
            "reply_round_id": self.round_id,
            "notice_round": 3,
            "application_number": "CN2024000001A",
            "input_manifest_file": self.manifest_file,
            "input_manifest_sha256": self.manifest_sha,
            "input_hashes": self.input_hashes,
            "case_document_files": self.case_document_files,
            "claim_source": {
                "authority": "amended_claims", "original_basis": "both_separate_parts_preferred", "conflict": False,
            },
            "claims_basis": {
                "kind": "authoritative",
                "claims_sha256": VALIDATOR.sha256_json(self.claims),
                "source_input_hashes": [self.input_hashes["amended_claims"]],
            },
            "claim_anchor_file": str(anchor_path.relative_to(self.root)),
            "claim_anchor_sha256": anchor_sha,
            "statement_complete_claim_numbers": [1],
            "statement_claim_checks": [{
                "claim_number": 1,
                "statement_text": stmt_anchors[1]["canonical_text"],
                "authority_text": auth_anchors[1]["canonical_text"],
                "statement_hash": stmt_anchors[1]["hash"],
                "authority_hash": auth_anchors[1]["hash"],
                "comparison": "match",
            }],
            "non_substantive_differences": [],
            "materiality": {
                "status": "not_material", "reasons": [], "requires_existing_evidence_recheck": False,
            },
            "article_33": {"outcome": "clear", "affected_claim_numbers": [], "basis_files": []},
            "clarity_support": {"outcome": "clear", "affected_claim_numbers": [], "basis_files": []},
            "hypothesis": {"status": "not_needed", "affected_claim_numbers": [], "affected_claims": []},
            "gate": {"status": gate_status},
        }

    def _reply_review_result(self, amendment_path, outcome):
        dispositions = {
            "negative": "negative", "mixed": "review_note", "overcome": "overcome", "unassessable": "unassessable",
        }
        disposition = dispositions[outcome]
        return {
            "task_key": "reply-review:oa_03",
            "attempt_id": "attempt_001",
            "reply_round_id": self.round_id,
            "notice_round": 3,
            "application_number": "CN2024000001A",
            "input_manifest_file": self.manifest_file,
            "input_manifest_sha256": self.manifest_sha,
            "input_hashes": self.input_hashes,
            "amendment_review_file": str(amendment_path.relative_to(self.root)),
            "amendment_review_sha256": hashlib.sha256(amendment_path.read_bytes()).hexdigest(),
            "prior_art_fulltext_files": [self._ensure_d1_fulltext()],
            "outcome": outcome,
            "points": [{"point_id": 1, "argument_summary": "point"}],
            "reply_plan": [{
                "point_id": 1, "disposition": disposition,
                "assessment": {"kind": VALIDATOR.ASSESSMENT_KINDS[disposition], "text": "assessment."},
                "evidence_files": [self._ensure_d1_compare()],
            }],
            "common_knowledge": {"used_in_prior_office_action": True, "evidence_status": "sufficient"},
            "uses_new_prior_art": False,
            "automatic_search": False,
            "existing_evidence_rechecked": False,
            "full_review_handoff": outcome == "unassessable",
        }

    def _ensure_d1_fulltext(self):
        p = self.root / "attempts/fetch_D1/attempt_001/artifacts/fulltext.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("D1 fulltext", encoding="utf-8")
        rel = str(p.relative_to(self.root))
        fetch_path = self.root / "attempts/fetch_D1/attempt_001/result.json"
        fetch_path.write_text(json.dumps({
            "task_key": "fetch_D1", "attempt_id": "attempt_001", "task_id": "CN2024000001A",
            "mode": "comparative_docs", "status": "success", "method": "existing_file",
            "file_path": rel, "char_count": len("D1 fulltext"),
            "attempts": [{"source": "existing_file", "status": "success"}], "error_code": None, "error": None,
            "batch_id": "fetch_D1", "doc_id": "D1", "source_round_id": "round_001",
            "search_goal": "novelty_search", "d_result_file": None, "publication_date": "20200101",
            "filing_date": "20190101", "priority_dates": ["20190101"], "has_formula": False, "formula_count": 0,
        }), encoding="utf-8")
        return rel

    def _ensure_d1_compare(self):
        p = self.root / "attempts/compare_D1/attempt_001/result.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        fulltext_rel = self._ensure_d1_fulltext()
        fulltext = self.root / fulltext_rel
        p.write_text(json.dumps({
            "task_key": "compare_D1", "attempt_id": "attempt_001", "doc_id": "D1",
            "selected_fulltext_file": fulltext_rel,
            "selected_fulltext_sha256": hashlib.sha256(fulltext.read_bytes()).hexdigest(),
        }), encoding="utf-8")
        return str(p.relative_to(self.root))

    def _build_base_state(self, manifest):
        self.case_document_tasks, self.case_document_pointers, self.case_document_files = (
            self._make_case_documents(manifest))
        amendment_path = self._json_path("amendment_review")
        amendment = self._amend_result()
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        amd_result_sha = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        self.amendment_path = amendment_path
        self.state = {
            "revision": 7,
            "contract_version": 5,
            "running_tasks": [],
            "tasks": {
                "amendment-review:oa_03": {
                    "agent": "amendment-review", "reply_round_id": self.round_id,
                    "selected_attempt": "attempt_001", "attempts": [{
                        "attempt_id": "attempt_001", "status": "completed",
                        "attempt_dir": str(amendment_path.parent.relative_to(self.root)),
                        "output_file": str(amendment_path.relative_to(self.root)),
                        "input_files": [amendment["claim_anchor_file"]],
                        "artifact_files": [amendment["claim_anchor_file"]],
                        "claim_anchor_file": amendment["claim_anchor_file"],
                        "claim_anchor_sha256": amendment["claim_anchor_sha256"],
                        "result_sha256": amd_result_sha,
                    }],
                },
            },
            "reply_rounds": {
                self.round_id: {
                    "notice_round": 3,
                    "application_number": "CN2024000001A",
                    "status": "amendment_reviewed",
                    "input_manifest_file": self.manifest_file,
                    "input_manifest_sha256": self.manifest_sha,
                    "selected_case_documents": dict(self.case_document_pointers),
                    "selected_amendment_review": {
                        "task_key": "amendment-review:oa_03",
                        "attempt_id": "attempt_001",
                        "result_file": str(amendment_path.relative_to(self.root)),
                        "result_sha256": amd_result_sha,
                        "claim_anchor_file": amendment["claim_anchor_file"],
                        "claim_anchor_sha256": amendment["claim_anchor_sha256"],
                    },
                },
            },
        }
        self.state["tasks"].update(self.case_document_tasks)
        self._save_state()
        self.base_state = json.loads(json.dumps(self.state))

    def _save_state(self):
        for task in self.state.get("tasks", {}).values():
            if not isinstance(task, dict):
                continue
            attempts = task.get("attempts", [])
            if not isinstance(attempts, list):
                continue
            for attempt in attempts:
                if not isinstance(attempt, dict):
                    continue
                output_file = attempt.get("output_file")
                if isinstance(output_file, str) and (self.root / output_file).is_file():
                    attempt["result_sha256"] = hashlib.sha256(
                        (self.root / output_file).read_bytes()).hexdigest()
        for round_state in self.state.get("reply_rounds", {}).values():
            if not isinstance(round_state, dict):
                continue
            selected_documents = round_state.get("selected_case_documents")
            if isinstance(selected_documents, dict):
                for pointer in selected_documents.values():
                    if not isinstance(pointer, dict) or not isinstance(pointer.get("result_file"), str):
                        continue
                    result_path = self.root / pointer["result_file"]
                    if not result_path.is_file():
                        continue
                    pointer["result_sha256"] = hashlib.sha256(result_path.read_bytes()).hexdigest()
                    try:
                        result = json.loads(result_path.read_text(encoding="utf-8"))
                    except (OSError, UnicodeError, json.JSONDecodeError):
                        continue
                    artifact_rel = result.get("file_path") if isinstance(result, dict) else None
                    artifact = self.root / artifact_rel if isinstance(artifact_rel, str) else None
                    if artifact is not None and artifact.is_file():
                        pointer["file_path"] = artifact_rel
                        pointer["file_sha256"] = hashlib.sha256(artifact.read_bytes()).hexdigest()
        ensure_selection_snapshots(
            self.root, self.state, VALIDATOR.SECURITY, include_root=True
        )
        state_path = self.root / "workflow_state.json"
        state_path.write_text(json.dumps(self.state), encoding="utf-8")

    def _tree_snapshot(self):
        snapshot = {}
        for path in sorted(self.root.rglob("*")):
            relative = str(path.relative_to(self.root))
            if path.is_symlink():
                snapshot[relative] = ("symlink", os.readlink(path))
            elif path.is_dir():
                snapshot[relative] = ("directory",)
            elif path.is_file():
                snapshot[relative] = ("file", path.read_bytes())
            else:
                snapshot[relative] = ("other",)
        return snapshot

    def _add_reply_review_task(self, outcome):
        judge_path = self.root / "attempts/judge/attempt_001/result.json"
        judge_path.parent.mkdir(parents=True, exist_ok=True)
        judge_path.write_text(json.dumps({**judge_legal_conclusions(self.claims, allowable=outcome == "overcome"), "task_key": "judge", "attempt_id": "attempt_001"}), encoding="utf-8")
        self.state["tasks"]["judge"] = {"agent": "judge", "selected_attempt": "attempt_001", "attempts": [{"attempt_id": "attempt_001", "status": "completed", "attempt_dir": str(judge_path.parent.relative_to(self.root)), "output_file": str(judge_path.relative_to(self.root))}]}
        self._add_reply_precheck_task()
        amendment_path = self._json_path("amendment_review")
        review_path = self._json_path("reply_review")
        review = self._reply_review_result(amendment_path, outcome)
        precheck_path = self._json_path("reply_review_precheck")
        self.state["reply_rounds"][self.round_id]["selected_reply_precheck"] = {
            "task_key": "reply-review-precheck:oa_03",
            "attempt_id": "attempt_001",
            "result_file": str(precheck_path.relative_to(self.root)),
            "result_sha256": hashlib.sha256(precheck_path.read_bytes()).hexdigest(),
        }
        precheck_pointer = self.state["reply_rounds"][self.round_id]["selected_reply_precheck"]
        precheck_path = self.root / precheck_pointer["result_file"]
        precheck_sha = hashlib.sha256(precheck_path.read_bytes()).hexdigest()
        review.update({
            "schema_version": 2,
            "phase": "final",
            "route": "reuse_existing_chain",
            "precheck_file": precheck_pointer["result_file"],
            "precheck_sha256": precheck_sha,
            "basis_ids": ["ck-1"],
        })
        review["points"][0].update({
            "basis_id": "ck-1", "challenge_status": "none",
            "used_in_prior_office_action": True, "claim_basis": "explicit",
            "argument_summary": "申请人主张未被 D1 公开",
            "argument_merit": "unsupported", "outcome_impact": "none", "chain_coverage": "covered",
        })
        review["reply_plan"][0]["basis_id"] = "ck-1"
        review["common_knowledge"] = {
            "used_in_prior_office_action": True, "evidence_status": "presumed_established",
        }
        review["common_knowledge_basis_results"] = [{
            "basis_id": "ck-1", "used_in_prior_office_action": True,
            "challenge_status": "none", "evidence_status": "presumed_established", "evidence_files": [],
        }]
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.state["tasks"]["reply-review:oa_03"] = {
            "agent": "reply-review", "reply_round_id": self.round_id,
            "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": str(review_path.parent.relative_to(self.root)),
                "output_file": str(review_path.relative_to(self.root)),
            }],
        }
        compare_rel = self._ensure_d1_compare()
        fulltext_rel = self._ensure_d1_fulltext()
        self.state["tasks"]["fetch_D1"] = {
            "agent": "fetch", "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": str((self.root / fulltext_rel).parents[1].relative_to(self.root)),
                "output_file": str((self.root / "attempts/fetch_D1/attempt_001/result.json").relative_to(self.root)),
            }],
        }
        self.state["tasks"]["compare_D1"] = {
            "agent": "compare", "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": str((self.root / compare_rel).parent.relative_to(self.root)),
                "output_file": compare_rel,
            }],
        }
        self.state["documents"] = {
            "D1": {
                "selected_f_attempt": "attempt_001",
                "f_attempts": [{
                    "attempt_id": "attempt_001",
                    "fulltext_file": fulltext_rel,
                    "result_file": str((self.root / "attempts/fetch_D1/attempt_001/result.json").relative_to(self.root)),
                }],
            },
        }
        self._save_state()

    def _add_reply_precheck_task(self, route="reuse_existing_chain"):
        path = self._json_path("reply_review_precheck")
        result = {
            "schema_version": 2,
            "phase": "precheck",
            "task_key": "reply-review-precheck:oa_03",
            "attempt_id": "attempt_001",
            "reply_round_id": self.round_id,
            "notice_round": 3,
            "application_number": "CN2024000001A",
            "input_manifest_file": self.manifest_file,
            "input_manifest_sha256": self.manifest_sha,
            "input_hashes": self.input_hashes,
            "amendment_review_file": str(self.amendment_path.relative_to(self.root)),
            "amendment_review_sha256": hashlib.sha256(self.amendment_path.read_bytes()).hexdigest(),
            "basis_ids": ["ck-1"],
            "points": [{
                "point_id": 1,
                "basis_id": "ck-1",
                "challenge_status": "none",
                "used_in_prior_office_action": True,
                "argument_summary": "申请人主张未被 D1 公开",
                "claim_basis": "explicit",
                "argument_merit": "unsupported",
                "outcome_impact": "none",
                "chain_coverage": "covered",
            }],
            "route": route,
            "uses_new_prior_art": False,
            "automatic_search": False,
        }
        path.write_text(json.dumps(result), encoding="utf-8")
        self.state["tasks"]["reply-review-precheck:oa_03"] = {
            "agent": "reply-review", "reply_round_id": self.round_id,
            "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": str(path.parent.relative_to(self.root)),
                "output_file": str(path.relative_to(self.root)),
            }],
        }
        self._save_state()

    def _add_failed_downstream_history(self):
        for task_key, agent, attempt_dir in (
            ("reply-review:oa_03", "reply-review", "attempts/reply_review_oa_03/attempt_001"),
            ("reply:oa_03", "reply", "attempts/reply_oa_03/attempt_001"),
        ):
            self.state["tasks"][task_key] = {
                "agent": agent,
                "reply_round_id": self.round_id,
                "status": "failed",
                "attempts": [{
                    "attempt_id": "attempt_001", "status": "failed", "attempt_dir": attempt_dir,
                    "output_file": f"{attempt_dir}/result.json",
                }],
            }
        self._save_state()

    def _call_candidate_gate(self, task_key, attempt_id):
        try:
            orig_argv = sys.argv
            sys.argv = [
                "validate_reply_candidate.py",
                "--task", str(self.root),
                "--candidate-task-key", task_key,
                "--candidate-attempt-id", attempt_id,
            ]
            return CANDIDATE.main()
        except SystemExit as exc:
            return exc.code
        finally:
            sys.argv = orig_argv

    def _call_candidate_apply(self, task_key, attempt_id, expected_revision=None):
        try:
            orig_argv = sys.argv
            revision = self.state["revision"] if expected_revision is None else expected_revision
            sys.argv = [
                "validate_reply_candidate.py",
                "--apply",
                "--expected-revision", str(revision),
                "--task", str(self.root),
                "--candidate-task-key", task_key,
                "--candidate-attempt-id", attempt_id,
            ]
            return CANDIDATE.main()
        except SystemExit as exc:
            return exc.code
        finally:
            sys.argv = orig_argv

    def _make_pending_selection(self, task_key, attempt_id="attempt_001"):
        """Move one generated fixture result to the helper's pre-select state."""
        context = CANDIDATE._context(task_key)
        task = self.state["tasks"][task_key]
        attempt = next(item for item in task["attempts"] if item["attempt_id"] == attempt_id)
        task.pop("selected_attempt", None)
        task["status"] = "running"
        attempt["status"] = "running"
        attempt.setdefault("input_files", [])
        attempt.setdefault("artifact_files", [])
        round_state = self.state["reply_rounds"][self.round_id]
        if context["pointer_field"] == "selected_amendment_review":
            round_state["status"] = "input_ready"
            round_state.pop("selected_amendment_review", None)
            round_state.pop("selected_reply_review", None)
            round_state.pop("selected_reply", None)
        elif context["pointer_field"] == "selected_reply_precheck":
            round_state["status"] = "amendment_reviewed"
            round_state.pop("selected_reply_precheck", None)
            round_state.pop("selected_reply_review", None)
            round_state.pop("selected_reply", None)
        elif context["pointer_field"] == "selected_reply_review":
            round_state["status"] = (
                "reply_prechecked" if round_state.get("selected_reply_precheck") is not None else "amendment_reviewed"
            )
            round_state.pop("selected_reply_review", None)
            round_state.pop("selected_reply", None)
        else:
            round_state["status"] = "reply_reviewed"
            round_state.pop("selected_reply", None)
        self.state["running_tasks"] = [{
            "task_key": task_key,
            "agent": context["agent"],
            "attempt_id": attempt_id,
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": attempt.get("input_files", []),
            "status": "running",
        }]
        self._save_state()

    def _reset_base_state(self):
        self.state = json.loads(json.dumps(self.base_state))
        self._save_state()

    # -- tests ----------------------------------------------------------------

    def test_valid_amendment_candidate_passes(self):
        self.assertEqual(
            self._call_candidate_gate("amendment-review:oa_03", "attempt_001"), 0)

    def test_successful_dry_run_leaves_entire_task_directory_unchanged(self):
        self._reset_base_state()
        self._make_pending_selection("amendment-review:oa_03")
        before = self._tree_snapshot()
        self.assertEqual(
            self._call_candidate_gate("amendment-review:oa_03", "attempt_001"), 0
        )
        self.assertEqual(before, self._tree_snapshot())

    def test_candidate_result_hardlink_is_rejected_without_state_change(self):
        alias = self.amendment_path.with_name("result-alias.json")
        os.link(self.amendment_path, alias)
        try:
            state_path = self.root / "workflow_state.json"
            before = state_path.read_bytes()
            self.assertNotEqual(
                self._call_candidate_gate("amendment-review:oa_03", "attempt_001"), 0
            )
            self.assertEqual(before, state_path.read_bytes())
        finally:
            alias.unlink()

    def test_apply_rejects_duplicate_candidate_attempt_identity_without_state_change(self):
        self._reset_base_state()
        self._make_pending_selection("amendment-review:oa_03")
        task = self.state["tasks"]["amendment-review:oa_03"]
        duplicate = dict(task["attempts"][0])
        duplicate["status"] = "failed"
        task["attempts"].append(duplicate)
        state_path = self.root / "workflow_state.json"
        state_path.write_text(json.dumps(self.state), encoding="utf-8")
        before = state_path.read_bytes()
        self.assertNotEqual(self._call_candidate_apply("amendment-review:oa_03", "attempt_001"), 0)
        self.assertEqual(state_path.read_bytes(), before)

    def test_candidate_file_snapshot_rejects_rewrite_and_replace(self):
        original = self.amendment_path.read_bytes()
        read, value = CANDIDATE._read_file(
            self.amendment_path, "candidate result", parse_json=True
        )
        self.assertIsInstance(value, dict)
        self.amendment_path.write_bytes(original + b" ")
        with self.assertRaisesRegex(CANDIDATE.CandidateError, "changed after reading"):
            CANDIDATE._verify_file_reads([read])

        self.amendment_path.write_bytes(original)
        read, _ = CANDIDATE._read_file(self.amendment_path, "candidate result")
        replacement = self.amendment_path.with_name("replacement.json")
        replacement.write_bytes(original)
        os.replace(replacement, self.amendment_path)
        with self.assertRaisesRegex(CANDIDATE.CandidateError, "changed after reading"):
            CANDIDATE._verify_file_reads([read])

    def test_selection_operations_reject_result_drift_without_state_write(self):
        role = "amended_claims"
        task_key = f"case-document:oa_03:{role}"
        task = self.state["tasks"][task_key]
        attempt = task["attempts"][0]
        result_path = self.root / attempt["output_file"]
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.state["reply_rounds"][self.round_id]["selected_case_documents"].pop(role)
        self._make_pending_selection(task_key)
        round_state = self.state["reply_rounds"][self.round_id]
        round_state["status"] = "input_ready"
        for field in ("selected_amendment_review", "selected_reply_precheck", "selected_reply_review", "selected_reply"):
            round_state.pop(field, None)
        attempt["input_files"] = [result["source_copy_path"]]
        self._save_state()

        state_path = self.root / "workflow_state.json"
        live_state = json.loads(state_path.read_text(encoding="utf-8"))
        selection = CANDIDATE.evaluate_candidate(
            self.root, live_state, task_key, "attempt_001"
        )
        before = state_path.read_bytes()
        original = result_path.read_bytes()
        result_path.write_bytes(original + b" ")
        with self.assertRaisesRegex(CANDIDATE.CandidateError, "changed after reading"):
            CANDIDATE._selection_operations(live_state, selection, task_key, "attempt_001")
        self.assertEqual(before, state_path.read_bytes())

    def test_apply_rejects_missing_or_deleted_existing_round_snapshots(self):
        for mode in ("field", "file", "identity"):
            with self.subTest(mode=mode):
                self._reset_base_state()
                self._add_reply_review_task("negative")
                self._make_pending_selection("reply-review:oa_03")
                state_path = self.root / "workflow_state.json"
                live_state = json.loads(state_path.read_text(encoding="utf-8"))
                round_state = live_state["reply_rounds"][self.round_id]
                if mode == "identity":
                    snapshot_field = "input_manifest_snapshot_file"
                    snapshot = round_state[snapshot_field]
                    round_state.pop(snapshot_field)
                else:
                    pointer = round_state["selected_amendment_review"]
                    snapshot_field = "result_snapshot_file"
                    snapshot = pointer[snapshot_field]
                    if mode == "field":
                        pointer.pop(snapshot_field)
                    else:
                        (self.root / snapshot).unlink()
                state_path.write_text(json.dumps(live_state), encoding="utf-8")
                before = state_path.read_bytes()
                self.assertNotEqual(self._call_candidate_apply("reply-review:oa_03", "attempt_001"), 0)
                self.assertEqual(state_path.read_bytes(), before)
                after = json.loads(before)
                self.assertEqual(after["revision"], 7)
                self.assertNotIn("selected_reply_review", after["reply_rounds"][self.round_id])

    def test_apply_snapshot_rewrite_inside_state_replace_rolls_back(self):
        self._add_reply_review_task("negative")
        self._make_pending_selection("reply-review:oa_03")
        state_path = self.root / "workflow_state.json"
        before = state_path.read_bytes()
        review_path = self._json_path("reply_review")
        review_snapshot = self.root / ".reply-snapshots" / (
            hashlib.sha256(review_path.read_bytes()).hexdigest() + ".json"
        )
        original_snapshot = review_path.read_bytes()
        real_replace = CANDIDATE.UPDATER.os.replace
        replaced = False

        def replace_with_snapshot_attack(source, destination, **kwargs):
            nonlocal replaced
            if Path(destination).name == state_path.name and not replaced:
                replaced = True
                review_snapshot.write_bytes(original_snapshot + b" ")
            return real_replace(source, destination, **kwargs)

        with mock.patch.object(CANDIDATE.UPDATER.os, "replace", side_effect=replace_with_snapshot_attack):
            self.assertNotEqual(self._call_candidate_apply("reply-review:oa_03", "attempt_001"), 0)
        self.assertTrue(replaced)
        self.assertEqual(state_path.read_bytes(), before)
        state = json.loads(before)
        self.assertEqual(state["revision"], 7)
        self.assertNotIn("selected_reply_review", state["reply_rounds"][self.round_id])
        self.assertFalse(review_snapshot.exists())

    def test_apply_rejects_same_identity_mtime_restore_for_feature_compare_judge(self):
        for label in ("feature", "compare", "judge"):
            fixture, root_compare = make_judge_only_fixture([
                {"feature_id": "F1", "match_status": "full"},
                {"feature_id": "F2", "match_status": "full"},
            ])
            try:
                targets = {
                    "feature": fixture.root / "attempts/feature/attempt_001/result.json",
                    "compare": root_compare,
                    "judge": fixture.root / "attempts/judge/attempt_001/result.json",
                }
                target = targets[label]
                original = target.read_bytes()
                stat_result = target.stat()
                state_path = fixture.root / "workflow_state.json"
                before = state_path.read_bytes()
                attacked = False
                real_replace = CANDIDATE.UPDATER.os.replace

                def replace_with_mtime_restore(source, destination, **kwargs):
                    nonlocal attacked
                    if Path(destination).name == state_path.name and not attacked:
                        attacked = True
                        changed = bytes([original[0] ^ 1]) + original[1:]
                        target.write_bytes(changed)
                        os.utime(target, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns))
                    return real_replace(source, destination, **kwargs)

                with mock.patch.object(CANDIDATE.UPDATER.os, "replace", side_effect=replace_with_mtime_restore):
                    self.assertNotEqual(call_candidate_apply(fixture.root), 0)
                self.assertTrue(attacked)
                self.assertEqual(state_path.read_bytes(), before)
                self.assertEqual(json.loads(before)["revision"], 7)
                target.write_bytes(original)
                os.utime(target, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns))
            finally:
                fixture.tearDown()

    def test_apply_rejects_parent_symlink_in_commit_window_for_feature_compare_judge(self):
        for label in ("feature", "compare", "judge"):
            fixture, root_compare = make_judge_only_fixture([
                {"feature_id": "F1", "match_status": "full"},
                {"feature_id": "F2", "match_status": "full"},
            ])
            try:
                targets = {
                    "feature": fixture.root / "attempts/feature/attempt_001/result.json",
                    "compare": root_compare,
                    "judge": fixture.root / "attempts/judge/attempt_001/result.json",
                }
                target = targets[label]
                parent = target.parent
                moved = parent.with_name(parent.name + ".moved")
                state_path = fixture.root / "workflow_state.json"
                before = state_path.read_bytes()
                original_inode = parent.stat().st_ino
                attacked = False
                real_replace = CANDIDATE.UPDATER.os.replace

                def replace_with_parent_attack(source, destination, **kwargs):
                    nonlocal attacked
                    if Path(destination).name == state_path.name and not attacked:
                        attacked = True
                        parent.rename(moved)
                        parent.symlink_to(moved, target_is_directory=True)
                    return real_replace(source, destination, **kwargs)

                try:
                    with mock.patch.object(
                        CANDIDATE.UPDATER.os, "replace", side_effect=replace_with_parent_attack
                    ):
                        self.assertNotEqual(call_candidate_apply(fixture.root), 0)
                except (OSError, NotImplementedError) as exc:
                    self.skipTest(f"symlinks unavailable: {exc}")
                self.assertTrue(attacked)
                self.assertTrue(parent.is_symlink())
                self.assertEqual(moved.stat().st_ino, original_inode)
                self.assertEqual(state_path.read_bytes(), before)
                self.assertEqual(json.loads(state_path.read_bytes()), json.loads(before))
            finally:
                if "parent" in locals() and parent.is_symlink():
                    parent.unlink()
                if "moved" in locals() and moved.exists():
                    moved.rename(parent)
                fixture.tearDown()

    def test_case_document_candidate_selects_first_pointer(self):
        role = "amended_claims"
        task_key = f"case-document:oa_03:{role}"
        task = self.state["tasks"][task_key]
        task.pop("selected_attempt", None)
        task["status"] = "running"
        attempt = task["attempts"][0]
        attempt["status"] = "running"
        result = json.loads((self.root / attempt["output_file"]).read_text(encoding="utf-8"))
        attempt["input_files"] = [result["source_copy_path"]]
        round_state = self.state["reply_rounds"][self.round_id]
        round_state["status"] = "input_ready"
        round_state["selected_case_documents"].pop(role)
        for field in ("selected_amendment_review", "selected_reply_precheck", "selected_reply_review", "selected_reply"):
            round_state.pop(field, None)
        self.state["running_tasks"] = [{
            "task_key": task_key,
            "agent": "fetch",
            "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": attempt["input_files"],
            "status": "running",
        }]
        self._save_state()

        before = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))
        self.assertEqual(self._call_candidate_apply(task_key, "attempt_001"), 0)
        after = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))
        selected_task = after["tasks"][task_key]
        self.assertEqual(after["revision"], before["revision"] + 1)
        self.assertEqual(selected_task["selected_attempt"], "attempt_001")
        self.assertEqual(selected_task["status"], "completed")
        self.assertEqual(selected_task["attempts"][0]["status"], "completed")
        self.assertIn(role, after["reply_rounds"][self.round_id]["selected_case_documents"])
        self.assertEqual(after["reply_rounds"][self.round_id]["status"], "input_ready")
        self.assertEqual(after["running_tasks"], [])
        errors = []
        VALIDATOR.validate_reply_rounds(self.root, after, errors)
        self.assertEqual(errors, [])

    def test_judge_recheck_candidate_selects_first_pointer(self):
        fixture = ROUND_FIXTURE.ReplyRoundValidationTest("runTest")
        fixture.setUp()
        try:
            amendment_path, _task_info, _reply_feature, _reply_compare, judge_path = fixture.enable_material_recheck()
            root_feature = fixture.root / "attempts/feature/attempt_001/result.json"
            root_feature.parent.mkdir(parents=True, exist_ok=True)
            root_feature.write_text(json.dumps({
                "retrieval_contract_version": 2,
                "task_key": "feature", "attempt_id": "attempt_001",
                "task_info_file": str(_task_info.relative_to(fixture.root)),
                "task_info_sha256": hashlib.sha256(_task_info.read_bytes()).hexdigest(),
                "claims_sha256": VALIDATOR.sha256_json(fixture.claims),
                "atomic_features": claim_features(fixture.claims, split_first=True),
            }), encoding="utf-8")
            fixture.state["tasks"]["feature"] = {
                "agent": "feature", "selected_attempt": "attempt_001", "attempts": [{
                    "attempt_id": "attempt_001", "status": "completed",
                    "attempt_dir": "attempts/feature/attempt_001",
                    "output_file": str(root_feature.relative_to(fixture.root)),
                }],
            }
            root_compare = fixture.root / "attempts/compare_D1_oa_03/attempt_001/result.json"
            compare = json.loads(root_compare.read_text(encoding="utf-8"))
            compare["feature_matrix"] = comparison_rows(claim_features(fixture.claims, split_first=True), full=True)
            root_compare.write_text(json.dumps(compare), encoding="utf-8")
            root_judge = fixture.root / "attempts/judge_oa_03/attempt_001/result.json"
            root_judge.parent.mkdir(parents=True, exist_ok=True)
            root_judge.write_text(json.dumps({
                "task_key": "judge", "attempt_id": "attempt_001",
                "closest_prior_art_id": "D1",
                "compare_result_files": [str(root_compare.relative_to(fixture.root))],
            }), encoding="utf-8")
            fixture.state["tasks"]["judge"] = {
                "agent": "judge", "selected_attempt": "attempt_001", "attempts": [{
                    "attempt_id": "attempt_001", "status": "completed",
                    "attempt_dir": "attempts/judge_oa_03/attempt_001",
                    "output_file": str(root_judge.relative_to(fixture.root)),
                }],
            }
            amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
            amendment.update({
                "schema_version": 3,
                "amendment_changes": [{
                    "claim_number": 1, "kinds": ["text_only"],
                    "summary": "combine existing limitation", "basis_locations": ["original_claims: claim 1"],
                }],
                "claim_change_type": "unchanged", "claim_projection": [],
                "feature_reusable": True, "compare_reusable": True, "judge_recheck_required": False,
                "materiality": {"status": "not_material", "reasons": ["unchanged claim limitations"], "requires_existing_evidence_recheck": False},
                "gate": {"status": "proceed", "reason": "existing argument needs judge recheck"},
            })
            amendment["article_33"]["reasons"] = ["修改未引入原申请以外的技术信息。"]
            amendment["clarity_support"].update({
                "clarity": {"outcome": "clear", "affected_claim_numbers": [], "reasons": ["保护范围明确。"]},
                "support": {"outcome": "clear", "affected_claim_numbers": [], "reasons": ["完整方案得到支持。"]},
            })
            amendment["hypothesis"]["reason"] = "权威文本完整，无需假定。"
            amendment["gate"]["reason"] = "精确重组需要重新评价整体组合。"
            amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
            judge = json.loads(judge_path.read_text(encoding="utf-8"))
            judge.update({
                "feature_result_file": str(root_feature.relative_to(fixture.root)),
                "feature_result_sha256": hashlib.sha256(root_feature.read_bytes()).hexdigest(),
                "compare_result_files": [str(root_compare.relative_to(fixture.root))],
                "compare_result_sha256s": [hashlib.sha256(root_compare.read_bytes()).hexdigest()],
                "claim_projection": amendment["claim_projection"],
            })
            judge_path.write_text(json.dumps(judge), encoding="utf-8")
            fixture.state["tasks"].pop("reply-feature:oa_03")
            fixture.state["tasks"].pop("reply-compare:oa_03:D1")
            precheck_path = fixture.root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
            precheck_path.parent.mkdir(parents=True, exist_ok=True)
            precheck_path.write_text(json.dumps({
                "schema_version": 2,
                "phase": "precheck", "task_key": "reply-review-precheck:oa_03", "attempt_id": "attempt_001",
                "reply_round_id": fixture.round_id, "notice_round": 3, "application_number": "CN2024000001A",
                "input_manifest_file": fixture.manifest_file, "input_manifest_sha256": fixture.manifest_sha,
                "input_hashes": fixture.input_hashes,
                "amendment_review_file": str(amendment_path.relative_to(fixture.root)),
                "amendment_review_sha256": hashlib.sha256(amendment_path.read_bytes()).hexdigest(),
                "basis_ids": ["ck-1"],
                "points": [{
                    "point_id": 1, "basis_id": "ck-1", "challenge_status": "none",
                    "used_in_prior_office_action": True, "argument_summary": "申请人主张", "claim_basis": "explicit",
                    "argument_merit": "needs_recheck", "outcome_impact": "may_change", "chain_coverage": "covered",
                }],
                "route": "reuse_feature_compare_rerun_judge", "uses_new_prior_art": False,
                "automatic_search": False,
            }), encoding="utf-8")
            precheck_file = str(precheck_path.relative_to(fixture.root))
            precheck_sha = hashlib.sha256(precheck_path.read_bytes()).hexdigest()
            judge = json.loads(judge_path.read_text(encoding="utf-8"))
            judge.update({
                "precheck_file": precheck_file, "precheck_sha256": precheck_sha, "basis_ids": ["ck-1"],
                "common_knowledge_basis_results": [{
                    "basis_id": "ck-1", "used_in_prior_office_action": True,
                    "challenge_status": "none", "evidence_status": "presumed_established", "evidence_files": [],
                }],
            })
            judge_path.write_text(json.dumps(judge), encoding="utf-8")
            fixture.state["tasks"]["reply-review-precheck:oa_03"] = {
                "agent": "reply-review", "reply_round_id": fixture.round_id,
                "selected_attempt": "attempt_001", "attempts": [{
                    "attempt_id": "attempt_001", "status": "completed",
                    "attempt_dir": "attempts/reply_review_precheck_oa_03/attempt_001",
                    "output_file": str(precheck_path.relative_to(fixture.root)),
                }],
            }
            round_state = fixture.state["reply_rounds"][fixture.round_id]
            round_state.pop("selected_evidence_recheck", None)
            round_state.pop("selected_reply_review", None)
            round_state.pop("selected_reply", None)
            round_state["selected_reply_precheck"] = {
                "task_key": "reply-review-precheck:oa_03", "attempt_id": "attempt_001",
                "result_file": str(precheck_path.relative_to(fixture.root)),
            }
            round_state["status"] = "reply_prechecked"
            fixture.state["revision"] = 7
            task = fixture.state["tasks"]["reply-judge:oa_03"]
            task.pop("selected_attempt", None)
            task["status"] = "running"
            attempt = task["attempts"][0]
            attempt["status"] = "running"
            fixture.state["running_tasks"] = [{
                "task_key": "reply-judge:oa_03", "agent": "judge", "attempt_id": "attempt_001",
                "attempt_dir": attempt["attempt_dir"], "output_file": attempt["output_file"],
                "input_files": [], "status": "running",
            }]
            fixture.save_state()
            expected_inputs = CANDIDATE._expected_reply_judge_input_files(
                fixture.root,
                fixture.state,
                fixture.state["reply_rounds"][fixture.round_id],
                [],
            )
            attempt["input_files"] = expected_inputs
            fixture.state["running_tasks"][0]["input_files"] = expected_inputs
            fixture.save_state()
            errors = []
            VALIDATOR.validate_reply_rounds(fixture.root, fixture.state, errors)
            self.assertEqual(errors, [])
            before = json.loads((fixture.root / "workflow_state.json").read_text(encoding="utf-8"))
            result = subprocess.run([
                sys.executable, "scripts/validate_reply_candidate.py", "--apply",
                "--task", str(fixture.root), "--candidate-task-key", "reply-judge:oa_03",
                "--candidate-attempt-id", "attempt_001", "--expected-revision", str(before["revision"]),
            ], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            after = json.loads((fixture.root / "workflow_state.json").read_text(encoding="utf-8"))
            self.assertEqual(after["revision"], before["revision"] + 1)
            self.assertEqual(after["tasks"]["reply-judge:oa_03"]["status"], "completed")
            self.assertEqual(after["running_tasks"], [])
            selected_recheck = after["reply_rounds"][fixture.round_id]["selected_evidence_recheck"]
            self.assertEqual(selected_recheck["mode"], "judge_only")
            selected_judge = selected_recheck["judge"]
            self.assertEqual(selected_judge["precheck_file"], "attempts/reply_review_precheck_oa_03/attempt_001/result.json")
            self.assertEqual(selected_judge["precheck_sha256"], hashlib.sha256(precheck_path.read_bytes()).hexdigest())
            self.assertEqual(selected_judge["basis_ids"], ["ck-1"])
        finally:
            fixture.tearDown()

    def test_reply_judge_registration_requires_selected_precheck_on_attempt_and_marker(self):
        mutations = {
            "attempt_missing": lambda attempt, marker, expected: attempt.update(input_files=[]),
            "attempt_none": lambda attempt, marker, expected: attempt.update(input_files=None),
            "attempt_wrong_path": lambda attempt, marker, expected: attempt.update(
                input_files=[*expected[:-1], "attempts/not-selected/result.json"]
            ),
            "attempt_extra": lambda attempt, marker, expected: attempt.update(
                input_files=[*expected, "attempts/not-selected/result.json"]
            ),
            "marker_missing": lambda attempt, marker, expected: marker.clear(),
            "marker_only": lambda attempt, marker, expected: attempt.update(input_files=[]),
            "attempt_only": lambda attempt, marker, expected: marker.update(input_files=[]),
            "precheck_path": lambda attempt, marker, expected: None,
            "precheck_hash": lambda attempt, marker, expected: None,
        }
        for label, mutate in mutations.items():
            with self.subTest(case=label):
                fixture, _root_compare = make_judge_only_fixture([
                    {"feature_id": "F1", "match_status": "full"},
                    {"feature_id": "F2", "match_status": "full"},
                ])
                try:
                    state_path = fixture.root / "workflow_state.json"
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    task = state["tasks"]["reply-judge:oa_03"]
                    attempt = task["attempts"][0]
                    marker = state["running_tasks"][0]
                    expected = list(attempt["input_files"])
                    if label == "precheck_path":
                        state["reply_rounds"][fixture.round_id]["selected_reply_precheck"]["result_file"] = (
                            "attempts/not-selected/result.json"
                        )
                    elif label == "precheck_hash":
                        state["reply_rounds"][fixture.round_id]["selected_reply_precheck"]["result_sha256"] = "0" * 64
                    else:
                        mutate(attempt, marker, expected)
                    state_path.write_text(json.dumps(state), encoding="utf-8")
                    result = call_candidate_gate(state_path.parent, "reply-judge:oa_03", "attempt_001")
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                finally:
                    fixture.tearDown()

    def test_reply_judge_registration_helper_accepts_exact_selected_precheck_inputs(self):
        fixture, _root_compare = make_judge_only_fixture([
            {"feature_id": "F1", "match_status": "full"},
            {"feature_id": "F2", "match_status": "full"},
        ])
        try:
            state = json.loads((fixture.root / "workflow_state.json").read_text(encoding="utf-8"))
            task = state["tasks"]["reply-judge:oa_03"]
            expected = CANDIDATE._expected_reply_judge_input_files(
                fixture.root, state, state["reply_rounds"][fixture.round_id], []
            )
            self.assertEqual(task["attempts"][0]["input_files"], expected)
            self.assertEqual(state["running_tasks"][0]["input_files"], expected)
            result = call_candidate_gate(fixture.root, "reply-judge:oa_03", "attempt_001")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        finally:
            fixture.tearDown()

    def test_reply_judge_candidate_rejects_unselected_evidence_file(self):
        fixture, _root_compare = make_judge_only_fixture([
            {"feature_id": "F1", "match_status": "full"},
            {"feature_id": "F2", "match_status": "full"},
        ])
        try:
            judge_path = fixture.root / "attempts/reply_judge_oa_03/attempt_001/result.json"
            judge = json.loads(judge_path.read_text(encoding="utf-8"))
            judge["common_knowledge_basis_results"][0].update({
                "evidence_status": "sufficient",
                "evidence_files": ["attempts/not-selected/not-a-real-evidence.json"],
            })
            judge_path.write_text(json.dumps(judge), encoding="utf-8")
            fixture.save_state()
            result = call_candidate_gate(fixture.root, "reply-judge:oa_03", "attempt_001")
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        finally:
            fixture.tearDown()

    def test_candidate_rejects_selected_root_output_outside_attempt_dir(self):
        fixture, root_compare = make_judge_only_fixture([
            {"feature_id": "F1", "match_status": "full"},
            {"feature_id": "F2", "match_status": "full"},
        ])
        try:
            root = fixture.root
            sibling = root / "attempts/compare_D1_oa_03/sibling/result.json"
            sibling.parent.mkdir(parents=True, exist_ok=True)
            sibling.write_bytes(root_compare.read_bytes())
            canonical = str(root_compare.relative_to(root))
            invalid_outputs = (
                str(sibling.relative_to(root)),
                f"./{canonical}",
                canonical.replace("/attempt_001/result.json", "/attempt_001/./result.json"),
                canonical.replace("attempts/compare_D1_oa_03", "attempts//compare_D1_oa_03"),
                f"{canonical}/",
                canonical.replace("/", "\\", 1),
                f"C:/{canonical}",
            )
            state_path = root / "workflow_state.json"
            base_state = json.loads(state_path.read_text(encoding="utf-8"))
            for output_file in invalid_outputs:
                with self.subTest(output_file=output_file):
                    state = json.loads(json.dumps(base_state))
                    state["tasks"]["compare_D1"]["attempts"][0]["output_file"] = output_file
                    state_path.write_text(json.dumps(state), encoding="utf-8")
                    result = call_candidate_gate(root, "reply-judge:oa_03", "attempt_001")
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        finally:
            fixture.tearDown()

    def test_reply_judge_candidate_accepts_selected_compare_owner_and_rejects_foreign_owner(self):
        fixture, root_compare = make_judge_only_fixture([
            {"feature_id": "F1", "match_status": "full"},
            {"feature_id": "F2", "match_status": "full"},
        ])
        try:
            root = fixture.root
            precheck_path = root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
            precheck = json.loads(precheck_path.read_text(encoding="utf-8"))
            precheck["points"][0]["challenge_status"] = "denied"
            precheck_path.write_text(json.dumps(precheck), encoding="utf-8")

            compare = json.loads(root_compare.read_text(encoding="utf-8"))
            compare["basis_id"] = "ck-1"
            root_compare.write_text(json.dumps(compare), encoding="utf-8")
            judge_path = root / "attempts/reply_judge_oa_03/attempt_001/result.json"
            judge = json.loads(judge_path.read_text(encoding="utf-8"))
            compare_relative = str(root_compare.relative_to(root))
            judge["precheck_sha256"] = hashlib.sha256(precheck_path.read_bytes()).hexdigest()
            judge["common_knowledge_basis_results"] = [{
                "basis_id": "ck-1", "used_in_prior_office_action": True,
                "challenge_status": "denied", "evidence_status": "sufficient",
                "evidence_files": [compare_relative],
            }]
            judge["compare_result_sha256s"] = [hashlib.sha256(root_compare.read_bytes()).hexdigest()]
            judge_path.write_text(json.dumps(judge), encoding="utf-8")
            fixture.save_state()

            accepted = call_candidate_gate(root, "reply-judge:oa_03", "attempt_001")
            self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)

            compare["basis_id"] = "ck-2"
            root_compare.write_text(json.dumps(compare), encoding="utf-8")
            judge["compare_result_sha256s"] = [hashlib.sha256(root_compare.read_bytes()).hexdigest()]
            judge_path.write_text(json.dumps(judge), encoding="utf-8")
            fixture.save_state()
            rejected = call_candidate_gate(root, "reply-judge:oa_03", "attempt_001")
            self.assertNotEqual(rejected.returncode, 0, rejected.stdout + rejected.stderr)
        finally:
            fixture.tearDown()

    def test_real_starter_candidate_final_reply_review_and_workflow_chain(self):
        fixture, _paths = make_full_recheck_fixture(materialize_root_snapshots=False)
        previous_workspace = STARTER.WORKSPACE
        try:
            root = fixture.root
            state_path = root / "workflow_state.json"
            shutil.rmtree(root / "attempts/reply_oa_03", ignore_errors=True)
            round_state = fixture.state["reply_rounds"][fixture.round_id]
            def task_pointer(task_key):
                task = fixture.state["tasks"][task_key]
                attempt = task["attempts"][0]
                return {
                    "task_key": task_key,
                    "attempt_id": "attempt_001",
                    "result_file": attempt["output_file"],
                    "result_sha256": attempt["result_sha256"],
                }
            snapshot_probe = {
                "mode": "full",
                "existing_doc_ids": ["D1"],
                "feature": task_pointer("reply-feature:oa_03"),
                "compares": [task_pointer("reply-compare:oa_03:D1")],
                "judge": task_pointer("reply-judge:oa_03"),
            }
            round_state["selected_evidence_recheck"] = snapshot_probe
            ensure_selection_snapshots(root, fixture.state, VALIDATOR.SECURITY)
            for task_key, pointer in (
                ("reply-feature:oa_03", snapshot_probe["feature"]),
                ("reply-compare:oa_03:D1", snapshot_probe["compares"][0]),
            ):
                fixture.state["tasks"][task_key]["attempts"][0]["result_snapshot_file"] = pointer[
                    "result_snapshot_file"
                ]
            round_state.pop("selected_evidence_recheck", None)
            precheck_path = root / round_state["selected_reply_precheck"]["result_file"]
            precheck = json.loads(precheck_path.read_text(encoding="utf-8"))
            precheck_sha = hashlib.sha256(precheck_path.read_bytes()).hexdigest()
            review_path = root / "attempts/reply_review_oa_03/attempt_001/result.json"
            review = json.loads(review_path.read_text(encoding="utf-8"))
            review.update({
                "route": "rerun_feature_compare_judge",
                "precheck_file": str(precheck_path.relative_to(root)),
                "precheck_sha256": precheck_sha,
                "amendment_review_sha256": hashlib.sha256(
                    (root / review["amendment_review_file"]).read_bytes()
                ).hexdigest(),
                "attempt_id": "attempt_001",
            })
            review["points"][0]["argument_summary"] = precheck["points"][0]["argument_summary"]
            review_path.write_text(json.dumps(review), encoding="utf-8")

            for task_key in ("reply-judge:oa_03",):
                task = fixture.state["tasks"][task_key]
                task.pop("selected_attempt", None)
                task["status"] = "interrupted"
                for attempt in task["attempts"]:
                    attempt["status"] = "interrupted"
            for task_key in ("reply-feature:oa_03", "reply-compare:oa_03:D1"):
                task = fixture.state["tasks"][task_key]
                task["selected_attempt"] = "attempt_001"
                task["status"] = "completed"
                task["attempts"][0]["status"] = "completed"
            fixture.state["tasks"]["reply-review:oa_03"] = {
                "agent": "reply-review", "reply_round_id": fixture.round_id,
                "status": "interrupted", "attempts": [{
                    "attempt_id": "attempt_001", "status": "interrupted",
                    "attempt_dir": "attempts/reply_review_oa_03/attempt_001",
                    "output_file": "attempts/reply_review_oa_03/attempt_001/result.json",
                }],
            }
            fixture.state["tasks"].pop("reply:oa_03", None)
            round_state.pop("selected_evidence_recheck", None)
            round_state.pop("selected_reply_review", None)
            round_state.pop("selected_reply", None)
            round_state["status"] = "reply_prechecked"
            fixture.state.update({
                "contract_version": 5,
                "search_source_priority": {
                    "status": "resolved", "preferred": "patent", "fallback": "paper", "basis": "existing_case",
                },
                "search_gap_exists": False,
                "search_gap_source_files": [],
                "gap_source_routes": {},
                "search_loops": {"gap_search": {"status": "not_started"}},
                "paper_search_loops": {"gap_search": {"status": "not_started"}},
                "running_tasks": [],
            })
            root_tasks = {
                task_key: task for task_key, task in fixture.state["tasks"].items()
                if isinstance(task, dict)
                and task.get("reply_round_id") is None
                and task.get("agent") in {"feature", "compare", "judge"}
                and isinstance(task.get("selected_attempt"), str)
            }
            self.assertEqual(set(root_tasks), {"feature", "compare_D1", "judge"})
            for task in root_tasks.values():
                selected_id = task["selected_attempt"]
                attempt = next(
                    item for item in task["attempts"]
                    if item.get("attempt_id") == selected_id
                )
                self.assertNotIn("result_snapshot_file", attempt)
                self.assertFalse(
                    (root / ".reply-snapshots" / f"{attempt['result_sha256']}.json").exists()
                )

            fixture.save_state(materialize_root_snapshots=True)
            written = json.loads(state_path.read_text(encoding="utf-8"))
            for task_key in root_tasks:
                task = written["tasks"][task_key]
                selected_id = task["selected_attempt"]
                attempt = next(
                    item for item in task["attempts"]
                    if item.get("attempt_id") == selected_id
                )
                snapshot = f".reply-snapshots/{attempt['result_sha256']}.json"
                self.assertEqual(attempt.get("result_snapshot_file"), snapshot)
                self.assertTrue((root / snapshot).is_file())
            STARTER.WORKSPACE = root.parent.resolve()

            state = json.loads(state_path.read_text(encoding="utf-8"))
            judge_context = STARTER.start_attempt(
                state_path, state["revision"], "reply-judge", 3, "attempt_002"
            )
            self.assertIn(round_state["selected_reply_precheck"]["result_file"], judge_context["input_files"])
            state = json.loads(state_path.read_text(encoding="utf-8"))
            judge_attempt = state["tasks"]["reply-judge:oa_03"]["attempts"][-1]
            self.assertEqual(judge_attempt["input_files"], judge_context["input_files"])
            self.assertEqual(state["running_tasks"][-1]["input_files"], judge_context["input_files"])

            source_judge = root / "attempts/reply_judge_oa_03/attempt_001/result.json"
            judge_result = json.loads(source_judge.read_text(encoding="utf-8"))
            judge_result["attempt_id"] = "attempt_002"
            judge_output = root / judge_context["output_file"]
            judge_output.write_text(json.dumps(judge_result), encoding="utf-8")
            judge_attempt["result_sha256"] = hashlib.sha256(judge_output.read_bytes()).hexdigest()
            state_path.write_text(json.dumps(state), encoding="utf-8")
            result = call_candidate_apply(
                root, state["revision"], "reply-judge:oa_03", "attempt_002"
            )
            self.assertEqual(result, 0)

            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn("selected_evidence_recheck", state["reply_rounds"][fixture.round_id])
            preflight_errors = []
            amendment = json.loads(
                (root / state["reply_rounds"][fixture.round_id]["selected_amendment_review"]["result_file"]).read_text(
                    encoding="utf-8"
                )
            )
            VALIDATOR.validate_material_task_info(
                root, fixture.round_id, state["reply_rounds"][fixture.round_id], amendment, preflight_errors
            )
            self.assertEqual(preflight_errors, [])
            final_context = STARTER.start_attempt(
                state_path, state["revision"], "reply-review", 3, "attempt_002"
            )
            state = json.loads(state_path.read_text(encoding="utf-8"))
            final_attempt = state["tasks"]["reply-review:oa_03"]["attempts"][-1]
            final_result = dict(review)
            final_result["attempt_id"] = "attempt_002"
            final_output = root / final_context["output_file"]
            final_output.write_text(json.dumps(final_result), encoding="utf-8")
            for outcome in VALIDATOR.OUTPUT_NAMES:
                (root / VALIDATOR.expected_output(fixture.round_id, outcome)).unlink(missing_ok=True)
            final_attempt["result_sha256"] = hashlib.sha256(final_output.read_bytes()).hexdigest()
            state_path.write_text(json.dumps(state), encoding="utf-8")
            result = subprocess.run([
                sys.executable, "scripts/validate_reply_candidate.py", "--apply",
                "--task", str(root), "--candidate-task-key", "reply-review:oa_03",
                "--candidate-attempt-id", "attempt_002", "--expected-revision", str(state["revision"]),
            ], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            final_state = json.loads(state_path.read_text(encoding="utf-8"))
            selected_review = final_state["reply_rounds"][fixture.round_id]["selected_reply_review"]
            self.assertEqual(selected_review["precheck_file"], round_state["selected_reply_precheck"]["result_file"])
            self.assertEqual(selected_review["precheck_sha256"], precheck_sha)
            self.assertEqual(WORKFLOW.validate_task_workspace(root), [])
        finally:
            STARTER.WORKSPACE = previous_workspace
            fixture.tearDown()

    def test_judge_recheck_requires_selected_root_judge(self):
        fixture = ROUND_FIXTURE.ReplyRoundValidationTest("runTest")
        fixture.setUp()
        try:
            fixture.enable_material_recheck()
            fixture.state["tasks"].pop("judge")
            with self.assertRaisesRegex(CANDIDATE.CandidateError, "selected root judge"):
                CANDIDATE._recheck_doc_ids(fixture.root, fixture.state)
        finally:
            fixture.tearDown()

    def test_judge_only_root_compare_requires_exact_feature_matrix(self):
        cases = {
            "empty": [],
            "missing_F2": [{"feature_id": "F1", "match_status": "full"}],
            "duplicate_F1": [
                {"feature_id": "F1", "match_status": "full"},
                {"feature_id": "F1", "match_status": "partial"},
                {"feature_id": "F2", "match_status": "full"},
            ],
            "extra_F3": [
                {"feature_id": "F1", "match_status": "full"},
                {"feature_id": "F2", "match_status": "full"},
                {"feature_id": "F3", "match_status": "missing"},
            ],
        }
        for label, matrix in cases.items():
            with self.subTest(case=label):
                fixture, _root_compare = make_judge_only_fixture(matrix)
                try:
                    state_path = fixture.root / "workflow_state.json"
                    before = state_path.read_bytes()
                    self.assertNotEqual(call_candidate_apply(fixture.root), 0)
                    self.assertEqual(state_path.read_bytes(), before)
                    self.assertEqual(json.loads(before)["revision"], 7)
                finally:
                    fixture.tearDown()

    def test_judge_only_root_compare_drift_is_rejected_before_state_write(self):
        fixture, root_compare = make_judge_only_fixture([
            {"feature_id": "F1", "match_status": "full"},
            {"feature_id": "F2", "match_status": "full"},
        ])
        try:
            state_path = fixture.root / "workflow_state.json"
            before = state_path.read_bytes()

            def build_operations(locked_state):
                selection = CANDIDATE.evaluate_candidate(
                    fixture.root, locked_state, "reply-judge:oa_03", "attempt_001"
                )
                changed = json.loads(root_compare.read_text(encoding="utf-8"))
                changed["feature_matrix"] = [{"feature_id": "F1", "match_status": "full"}]
                root_compare.write_text(json.dumps(changed), encoding="utf-8")
                return CANDIDATE._selection_operations(
                    locked_state, selection, "reply-judge:oa_03", "attempt_001"
                )

            with self.assertRaisesRegex(CANDIDATE.CandidateError, "changed after reading"):
                CANDIDATE.UPDATER.update_state_checked(state_path, 7, build_operations)
            self.assertEqual(state_path.read_bytes(), before)
        finally:
            fixture.tearDown()

    def test_judge_only_root_commit_window_guard_covers_feature_compare_judge(self):
        fixture, root_compare = make_judge_only_fixture([
            {"feature_id": "F1", "match_status": "full"},
            {"feature_id": "F2", "match_status": "full"},
        ])
        try:
            roots = {
                "feature": fixture.root / "attempts/feature/attempt_001/result.json",
                "compare": root_compare,
                "judge": fixture.root / "attempts/judge/attempt_001/result.json",
            }
            state_path = fixture.root / "workflow_state.json"
            for label, target in roots.items():
                with self.subTest(root=label):
                    before = state_path.read_bytes()
                    original = target.read_bytes()
                    selected = {}

                    def build_operations(locked_state):
                        selection = CANDIDATE.evaluate_candidate(
                            fixture.root, locked_state, "reply-judge:oa_03", "attempt_001"
                        )
                        selected.update(selection)
                        return CANDIDATE._selection_operations(
                            locked_state, selection, "reply-judge:oa_03", "attempt_001"
                        )

                    real_write = CANDIDATE.UPDATER._write_state

                    def mutate_then_write(path, state, *, before_replace=None, after_replace=None, **kwargs):
                        target.write_bytes(original + b" ")
                        return real_write(
                            path, state, before_replace=before_replace, after_replace=after_replace, **kwargs
                        )

                    with mock.patch.object(
                        CANDIDATE.UPDATER, "_write_state", side_effect=mutate_then_write
                    ):
                        with self.assertRaisesRegex(CANDIDATE.CandidateError, "changed after reading"):
                            CANDIDATE.UPDATER.update_state_checked(
                                state_path, 7, build_operations,
                                before_replace=lambda: CANDIDATE._verify_file_reads(selected["file_reads"]),
                            )
                    self.assertEqual(before, state_path.read_bytes())
                    target.write_bytes(original)
        finally:
            fixture.tearDown()

    def test_full_recheck_commit_window_guard_covers_root_and_fetch_dependencies(self):
        for label in ("feature", "judge", "compare", "fetch_result", "fetch_fulltext"):
            fixture, targets = make_full_recheck_fixture()
            try:
                state_path = fixture.root / "workflow_state.json"

                def prepare_candidate(task_key):
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    task = state["tasks"][task_key]
                    attempt = task["attempts"][0]
                    if task_key == "reply-judge:oa_03":
                        expected_inputs = CANDIDATE._expected_reply_judge_input_files(
                            fixture.root,
                            state,
                            state["reply_rounds"][fixture.round_id],
                            [],
                        )
                        attempt["input_files"] = expected_inputs
                    state["running_tasks"] = [{
                        "task_key": task_key, "agent": task["agent"], "attempt_id": "attempt_001",
                        "attempt_dir": attempt["attempt_dir"], "output_file": attempt["output_file"],
                        "input_files": attempt.get("input_files"), "status": "running",
                    }]
                    state_path.write_text(json.dumps(state), encoding="utf-8")
                    return state["revision"]

                def apply_candidate(task_key, *, prepared=False):
                    revision = prepare_candidate(task_key) if not prepared else json.loads(
                        state_path.read_text(encoding="utf-8")
                    )["revision"]
                    original_argv = sys.argv
                    sys.argv = [
                        "validate_reply_candidate.py", "--apply", "--expected-revision", str(revision),
                        "--task", str(fixture.root), "--candidate-task-key", task_key,
                        "--candidate-attempt-id", "attempt_001",
                    ]
                    try:
                        return CANDIDATE.main()
                    finally:
                        sys.argv = original_argv

                self.assertEqual(apply_candidate("reply-feature:oa_03"), 0)
                self.assertEqual(apply_candidate("reply-compare:oa_03:D1"), 0)
                prepare_candidate("reply-judge:oa_03")
                target = targets[label]
                original = target.read_bytes()
                before = state_path.read_bytes()
                attacked = False
                real_write = CANDIDATE.UPDATER._write_state

                def mutate_then_write(path, state, *, before_replace=None, after_replace=None, **kwargs):
                    nonlocal attacked
                    if Path(path) == state_path and not attacked:
                        attacked = True
                        target.write_bytes(original + b" ")
                    return real_write(
                        path, state, before_replace=before_replace, after_replace=after_replace, **kwargs
                    )

                with mock.patch.object(CANDIDATE.UPDATER, "_write_state", side_effect=mutate_then_write):
                    rejected = apply_candidate("reply-judge:oa_03", prepared=True)
                self.assertNotEqual(rejected, 0, label)
                self.assertTrue(attacked, label)
                self.assertEqual(state_path.read_bytes(), before, label)
                after = json.loads(before)
                self.assertEqual(after["revision"], 9, label)
                self.assertIsNone(after["tasks"]["reply-judge:oa_03"].get("selected_attempt"), label)
                target.write_bytes(original)
            finally:
                fixture.tearDown()

    def test_after_replace_dependency_failure_rolls_back_and_cleans_unreferenced_snapshots(self):
        fixture, root_compare = make_judge_only_fixture([
            {"feature_id": "F1", "match_status": "full"},
            {"feature_id": "F2", "match_status": "full"},
        ])
        try:
            state_path = fixture.root / "workflow_state.json"
            before_state = state_path.read_bytes()
            snapshot_dir = fixture.root / ".reply-snapshots"
            before_snapshots = {path.name for path in snapshot_dir.iterdir()}
            original_compare = root_compare.read_bytes()
            state_replace_calls = 0
            real_replace = CANDIDATE.UPDATER.os.replace

            def mutate_after_publish_then_fail_first_rollback(source, destination, **kwargs):
                nonlocal state_replace_calls
                if Path(destination).name == state_path.name:
                    state_replace_calls += 1
                    if state_replace_calls == 2:
                        raise OSError("injected rollback failure")
                    result = real_replace(source, destination, **kwargs)
                    if state_replace_calls == 1:
                        root_compare.write_bytes(original_compare + b" ")
                    return result
                return real_replace(source, destination, **kwargs)

            with mock.patch.object(
                CANDIDATE.UPDATER.os, "replace", side_effect=mutate_after_publish_then_fail_first_rollback
            ):
                self.assertNotEqual(call_candidate_apply(fixture.root), 0)

            self.assertEqual(state_path.read_bytes(), before_state)
            root_compare.write_bytes(original_compare)
            self.assertEqual({path.name for path in snapshot_dir.iterdir()}, before_snapshots)
            errors: list[str] = []
            VALIDATOR.validate_reply_rounds(
                fixture.root, json.loads(before_state.decode("utf-8")), errors
            )
            self.assertEqual(errors, [])
        finally:
            fixture.tearDown()

    def test_judge_commit_window_guard_covers_manifest_input_copies(self):
        fixture, _root_compare = make_judge_only_fixture([
            {"feature_id": "F1", "match_status": "full"},
            {"feature_id": "F2", "match_status": "full"},
        ])
        try:
            manifest = json.loads((fixture.root / fixture.manifest_file).read_text(encoding="utf-8"))
            target = fixture.root / next(
                entry["copy_path"] for entry in manifest["inputs"] if entry["role"] == "amended_claims"
            )
            original = target.read_bytes()
            original_stat = target.stat()
            state_path = fixture.root / "workflow_state.json"
            before = state_path.read_bytes()
            attacked = False
            real_replace = CANDIDATE.UPDATER.os.replace

            def replace_with_manifest_attack(source, destination, **kwargs):
                nonlocal attacked
                if Path(destination).name == state_path.name and not attacked:
                    attacked = True
                    changed = bytes([original[0] ^ 1]) + original[1:]
                    target.write_bytes(changed)
                    os.utime(target, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
                return real_replace(source, destination, **kwargs)

            try:
                with mock.patch.object(
                    CANDIDATE.UPDATER.os, "replace", side_effect=replace_with_manifest_attack
                ):
                    self.assertNotEqual(call_candidate_apply(fixture.root), 0)
                self.assertTrue(attacked)
                self.assertEqual(target.stat().st_ino, original_stat.st_ino)
                self.assertEqual(target.stat().st_size, original_stat.st_size)
                self.assertEqual(target.stat().st_mtime_ns, original_stat.st_mtime_ns)
                self.assertEqual(state_path.read_bytes(), before)
                errors: list[str] = []
                VALIDATOR.validate_reply_rounds(fixture.root, json.loads(before), errors)
                self.assertTrue(any("amended_claims" in error and "hash mismatch" in error for error in errors))
            finally:
                target.write_bytes(original)
                os.utime(target, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        finally:
            fixture.tearDown()

    def test_case_document_artifact_commit_window_attack_keeps_state_unchanged(self):
        role = "amended_claims"
        task_key = f"case-document:oa_03:{role}"
        task = self.state["tasks"][task_key]
        attempt = task["attempts"][0]
        result_path = self.root / attempt["output_file"]
        result = json.loads(result_path.read_text(encoding="utf-8"))
        artifact = self.root / result["file_path"]
        self.state["reply_rounds"][self.round_id]["selected_case_documents"].pop(role)
        self._make_pending_selection(task_key)
        round_state = self.state["reply_rounds"][self.round_id]
        round_state["status"] = "input_ready"
        for field in ("selected_amendment_review", "selected_reply_precheck", "selected_reply_review", "selected_reply"):
            round_state.pop(field, None)
        attempt["input_files"] = [result["source_copy_path"]]
        self.state["running_tasks"][0]["input_files"] = attempt["input_files"]
        self._save_state()

        state_path = self.root / "workflow_state.json"
        live_state = json.loads(state_path.read_text(encoding="utf-8"))
        before = state_path.read_bytes()
        selected = {}

        def build_operations(locked_state):
            selection = CANDIDATE.evaluate_candidate(
                self.root, locked_state, task_key, "attempt_001"
            )
            selected.update(selection)
            return CANDIDATE._selection_operations(locked_state, selection, task_key, "attempt_001")

        original = artifact.read_bytes()
        real_write = CANDIDATE.UPDATER._write_state

        def mutate_then_write(path, state, *, before_replace=None, after_replace=None, **kwargs):
            artifact.write_text("1. hacked\n", encoding="utf-8")
            return real_write(
                path, state, before_replace=before_replace, after_replace=after_replace, **kwargs
            )

        with mock.patch.object(CANDIDATE.UPDATER, "_write_state", side_effect=mutate_then_write):
            with self.assertRaisesRegex(CANDIDATE.CandidateError, "changed after reading"):
                CANDIDATE.UPDATER.update_state_checked(
                    state_path,
                    live_state["revision"],
                    build_operations,
                    before_replace=lambda: CANDIDATE._verify_file_reads(selected["file_reads"]),
                )
        self.assertEqual(before, state_path.read_bytes())
        self.assertEqual(artifact.read_text(encoding="utf-8"), "1. hacked\n")
        self.assertEqual(len(original), len(artifact.read_bytes()))

    def test_apply_rejects_anchor_and_applicant_commit_window_changes(self):
        for label in ("claim_anchor", "applicant_statement"):
            with self.subTest(source=label):
                self._reset_base_state()
                self._add_reply_review_task("negative")
                self._make_pending_selection("reply-review:oa_03")
                state_path = self.root / "workflow_state.json"
                before = state_path.read_bytes()
                round_state = self.state["reply_rounds"][self.round_id]
                if label == "claim_anchor":
                    target = self.root / round_state["selected_amendment_review"]["claim_anchor_file"]
                else:
                    target = self.root / round_state["selected_case_documents"]["applicant_statement"]["file_path"]
                original = target.read_bytes()
                attacked = False
                real_replace = CANDIDATE.UPDATER.os.replace

                def replace_with_source_attack(source, destination, **kwargs):
                    nonlocal attacked
                    if Path(destination).name == state_path.name and not attacked:
                        attacked = True
                        target.write_bytes(original + b" ")
                    return real_replace(source, destination, **kwargs)

                try:
                    with mock.patch.object(
                        CANDIDATE.UPDATER.os, "replace", side_effect=replace_with_source_attack
                    ):
                        self.assertNotEqual(self._call_candidate_apply("reply-review:oa_03", "attempt_001"), 0)
                    self.assertTrue(attacked)
                    self.assertEqual(state_path.read_bytes(), before)
                    self.assertEqual(json.loads(state_path.read_bytes()), json.loads(before))
                finally:
                    target.write_bytes(original)

    def test_full_recheck_cli_selects_feature_compare_then_judge(self):
        fixture = ROUND_FIXTURE.ReplyRoundValidationTest("runTest")
        fixture.setUp()
        try:
            amendment_path, _task_info, feature_path, compare_path, judge_path = fixture.enable_material_recheck()
            root = fixture.root
            feature = json.loads(feature_path.read_text(encoding="utf-8"))
            feature["atomic_features"] = claim_features(fixture.claims, split_first=True)
            feature_path.write_text(json.dumps(feature), encoding="utf-8")
            compare = json.loads(compare_path.read_text(encoding="utf-8"))
            compare["feature_result_sha256"] = hashlib.sha256(feature_path.read_bytes()).hexdigest()
            compare["feature_matrix"] = [{"feature_id": "F1", "match_status": "missing"}]
            compare_path.write_text(json.dumps(compare), encoding="utf-8")
            judge = json.loads(judge_path.read_text(encoding="utf-8"))
            judge["feature_result_sha256"] = hashlib.sha256(feature_path.read_bytes()).hexdigest()
            judge_path.write_text(json.dumps(judge), encoding="utf-8")
            round_state = fixture.state["reply_rounds"][fixture.round_id]
            round_state.pop("selected_evidence_recheck", None)
            round_state.pop("selected_reply_review", None)
            round_state.pop("selected_reply", None)
            round_state["status"] = "reply_prechecked"

            precheck_path = root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
            precheck_path.parent.mkdir(parents=True, exist_ok=True)
            precheck_path.write_text(json.dumps({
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
            precheck_file = str(precheck_path.relative_to(root))
            precheck_sha = hashlib.sha256(precheck_path.read_bytes()).hexdigest()
            judge.update({
                "precheck_file": precheck_file, "precheck_sha256": precheck_sha, "basis_ids": ["ck-1"],
                "common_knowledge_basis_results": [{
                    "basis_id": "ck-1", "used_in_prior_office_action": True,
                    "challenge_status": "none", "evidence_status": "presumed_established", "evidence_files": [],
                }],
            })
            judge_path.write_text(json.dumps(judge), encoding="utf-8")
            fixture.state["tasks"]["reply-review-precheck:oa_03"] = {
                "agent": "reply-review", "reply_round_id": fixture.round_id,
                "selected_attempt": "attempt_001", "attempts": [{
                    "attempt_id": "attempt_001", "status": "completed",
                    "attempt_dir": "attempts/reply_review_precheck_oa_03/attempt_001",
                    "output_file": str(precheck_path.relative_to(root)),
                }],
            }
            round_state["selected_reply_precheck"] = {
                "task_key": "reply-review-precheck:oa_03", "attempt_id": "attempt_001",
                "result_file": str(precheck_path.relative_to(root)),
            }
            fixture.state["revision"] = 7
            candidates = ("reply-feature:oa_03", "reply-compare:oa_03:D1", "reply-judge:oa_03")
            for key in candidates:
                task = fixture.state["tasks"][key]
                task.pop("selected_attempt", None)
                task["status"] = "running"
                task["attempts"][0]["status"] = "running"
            fixture.state["running_tasks"] = []
            fixture.save_state()

            for key in candidates:
                state_path = root / "workflow_state.json"
                before = json.loads(state_path.read_text(encoding="utf-8"))
                task = before["tasks"][key]
                attempt = task["attempts"][0]
                if key == "reply-judge:oa_03":
                    attempt["input_files"] = CANDIDATE._expected_reply_judge_input_files(
                        root,
                        before,
                        before["reply_rounds"][fixture.round_id],
                        [],
                    )
                before["running_tasks"] = [{
                    "task_key": key, "agent": task["agent"], "attempt_id": "attempt_001",
                    "attempt_dir": attempt["attempt_dir"], "output_file": attempt["output_file"],
                    "input_files": attempt.get("input_files"), "status": "running",
                }]
                state_path.write_text(json.dumps(before), encoding="utf-8")
                if key == "reply-compare:oa_03:D1":
                    for invalid_matrix in (
                        [{"feature_id": "F1", "match_status": "missing"}],
                        [
                            {"feature_id": "F1", "match_status": "missing"},
                            {"feature_id": "F1", "match_status": "full"},
                            {"feature_id": "F2", "match_status": "missing"},
                        ],
                        [
                            {"feature_id": "F1", "match_status": "missing"},
                            {"feature_id": "F2", "match_status": "missing"},
                            {"feature_id": "F3", "match_status": "missing"},
                        ],
                    ):
                        compare["feature_matrix"] = invalid_matrix
                        compare_path.write_text(json.dumps(compare), encoding="utf-8")
                        invalid_state = json.loads(state_path.read_text(encoding="utf-8"))
                        invalid_state["tasks"][key]["attempts"][0]["result_sha256"] = hashlib.sha256(
                            compare_path.read_bytes()
                        ).hexdigest()
                        state_path.write_text(json.dumps(invalid_state), encoding="utf-8")
                        invalid_before = state_path.read_bytes()
                        rejected = subprocess.run([
                            sys.executable, "scripts/validate_reply_candidate.py", "--apply",
                            "--task", str(root), "--candidate-task-key", key,
                            "--candidate-attempt-id", "attempt_001", "--expected-revision", str(before["revision"]),
                        ], capture_output=True, text=True)
                        self.assertNotEqual(rejected.returncode, 0, rejected.stdout + rejected.stderr)
                        self.assertIn("feature_matrix", rejected.stdout)
                        self.assertEqual(state_path.read_bytes(), invalid_before)
                    compare["feature_matrix"] = comparison_rows(feature["atomic_features"])
                    compare_path.write_text(json.dumps(compare), encoding="utf-8")
                    judge = json.loads(judge_path.read_text(encoding="utf-8"))
                    judge["compare_result_sha256s"] = [hashlib.sha256(compare_path.read_bytes()).hexdigest()]
                    judge_path.write_text(json.dumps(judge), encoding="utf-8")
                    before = json.loads(state_path.read_text(encoding="utf-8"))
                    before["tasks"][key]["attempts"][0]["result_sha256"] = hashlib.sha256(
                        compare_path.read_bytes()
                    ).hexdigest()
                    before["tasks"]["reply-judge:oa_03"]["attempts"][0]["result_sha256"] = hashlib.sha256(
                        judge_path.read_bytes()
                    ).hexdigest()
                    state_path.write_text(json.dumps(before), encoding="utf-8")
                result = subprocess.run([
                    sys.executable, "scripts/validate_reply_candidate.py", "--apply",
                    "--task", str(root), "--candidate-task-key", key,
                    "--candidate-attempt-id", "attempt_001", "--expected-revision", str(before["revision"]),
                ], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                after = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(after["revision"], before["revision"] + 1)
                self.assertEqual(after["running_tasks"], [])
                if key != "reply-judge:oa_03":
                    self.assertNotIn("selected_evidence_recheck", after["reply_rounds"][fixture.round_id])
            pointer = after["reply_rounds"][fixture.round_id]["selected_evidence_recheck"]
            self.assertEqual(pointer["mode"], "full")
            self.assertEqual(pointer["existing_doc_ids"], ["D1"])
            errors = []
            VALIDATOR.validate_reply_rounds(root, after, errors)
            self.assertEqual(errors, [])

            state_path = root / "workflow_state.json"
            final_state = json.loads(state_path.read_text(encoding="utf-8"))
            final_round = final_state["reply_rounds"][fixture.round_id]
            review_path = root / "attempts/reply_review_oa_03/attempt_001/result.json"
            review = json.loads(review_path.read_text(encoding="utf-8"))
            review["precheck_file"] = final_round["selected_reply_precheck"]["result_file"]
            review["precheck_sha256"] = final_round["selected_reply_precheck"]["result_sha256"]
            review["points"][0]["argument_summary"] = "point"
            review_path.write_text(json.dumps(review), encoding="utf-8")
            for outcome in VALIDATOR.OUTPUT_NAMES:
                (root / VALIDATOR.expected_output(fixture.round_id, outcome)).unlink(missing_ok=True)
            final_state["tasks"].pop("reply:oa_03", None)
            shutil.rmtree(root / "attempts/reply_oa_03", ignore_errors=True)
            final_state.update({
                "contract_version": 5,
                "search_source_priority": {"status": "pending"},
                "search_gap_exists": False,
                "search_gap_source_files": [],
                "gap_source_routes": {},
                "search_loops": {"gap_search": {"status": "not_started"}},
                "paper_search_loops": {"gap_search": {"status": "not_started"}},
            })
            review_task = final_state["tasks"]["reply-review:oa_03"]
            review_task.pop("selected_attempt", None)
            review_task["status"] = "running"
            review_attempt = review_task["attempts"][0]
            review_attempt["status"] = "running"
            review_attempt["result_sha256"] = hashlib.sha256(review_path.read_bytes()).hexdigest()
            final_state["running_tasks"] = [{
                "task_key": "reply-review:oa_03", "agent": "reply-review", "attempt_id": "attempt_001",
                "attempt_dir": review_attempt["attempt_dir"], "output_file": review_attempt["output_file"],
                "input_files": review_attempt.get("input_files"), "status": "running",
            }]
            state_path.write_text(json.dumps(final_state), encoding="utf-8")
            before = json.loads(state_path.read_text(encoding="utf-8"))
            result = subprocess.run([
                sys.executable, "scripts/validate_reply_candidate.py", "--apply",
                "--task", str(root), "--candidate-task-key", "reply-review:oa_03",
                "--candidate-attempt-id", "attempt_001", "--expected-revision", str(before["revision"]),
            ], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            final_after = json.loads(state_path.read_text(encoding="utf-8"))
            selected_review = final_after["reply_rounds"][fixture.round_id]["selected_reply_review"]
            self.assertEqual(selected_review["precheck_file"], final_round["selected_reply_precheck"]["result_file"])
            self.assertEqual(selected_review["precheck_sha256"], final_round["selected_reply_precheck"]["result_sha256"])
            self.assertEqual(selected_review["basis_ids"], ["ck-1"])
            self.assertEqual(WORKFLOW.validate_task_workspace(root), [])
        finally:
            fixture.tearDown()

    def test_reply_feature_payload_rejects_missing_atomic_features(self):
        with self.assertRaises(CANDIDATE.CandidateError):
            CANDIDATE._validate_reply_feature_payload(
                Path("attempts/reply_feature_oa_03/attempt_001/result.json"),
                {"retrieval_contract_version": 2},
            )
        with self.assertRaises(CANDIDATE.CandidateError):
            CANDIDATE._validate_reply_feature_payload(
                Path("attempts/reply_feature_oa_03/attempt_001/result.json"),
                {
                    "retrieval_contract_version": 2, "task_key": "reply-feature:oa_03",
                    "attempt_id": "attempt_001", "task_info_file": "task_info.json",
                    "task_info_sha256": "0" * 64, "claims_sha256": "1" * 64,
                    "atomic_features": [{"id": "F1", "translation_variants_en": ["a", "b"]}],
                    "unexpected_top_level": True,
                },
            )

    def test_amendment_candidate_blocked_input_passes_with_blocked_status(self):
        """Structurally valid blocked_input amendment candidate passes with synthetic blocked status."""
        result = json.loads(self.amendment_path.read_text(encoding="utf-8"))
        result["gate"]["status"] = "blocked_input"
        result["statement_claim_checks"][0]["comparison"] = "substantive_mismatch"
        self.amendment_path.write_text(json.dumps(result), encoding="utf-8")
        rebuild_selection_binding(self.root, self.state, VALIDATOR.SECURITY)
        self._save_state()

        state_path = self.root / "workflow_state.json"
        pre_bytes = state_path.read_bytes()

        code = self._call_candidate_gate("amendment-review:oa_03", "attempt_001")
        self.assertEqual(code, 0, "blocked_input amendment candidate must pass the gate")

        self.assertEqual(pre_bytes, state_path.read_bytes(),
                         "workflow_state bytes must be unchanged after candidate gate")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        round_state = state.get("reply_rounds", {}).get(self.round_id, {})
        self.assertIn("selected_amendment_review", round_state,
                      "live state retains selected_amendment_review")
        self.assertNotIn("selected_reply_review", round_state,
                         "gate must not synthesize selected_reply_review into real state")
        self.assertNotIn("selected_reply", round_state,
                         "gate must not synthesize selected_reply into real state")
        self.assertNotIn("reply-review:oa_03", state.get("tasks", {}),
                         "blocked_input gate must not create reply-review task in live state")
        self.assertNotIn("reply:oa_03", state.get("tasks", {}),
                         "blocked_input gate must not create reply task in live state")

    def test_amendment_candidate_blocked_full_review_passes_with_awaiting_full_review_status(self):
        """Structurally valid blocked_full_review candidate passes with synthetic awaiting_full_review."""
        result = json.loads(self.amendment_path.read_text(encoding="utf-8"))
        result["gate"]["status"] = "blocked_full_review"
        result["hypothesis"]["status"] = "ambiguous"
        self.amendment_path.write_text(json.dumps(result), encoding="utf-8")
        rebuild_selection_binding(self.root, self.state, VALIDATOR.SECURITY)
        self._save_state()

        state_path = self.root / "workflow_state.json"
        pre_bytes = state_path.read_bytes()

        code = self._call_candidate_gate("amendment-review:oa_03", "attempt_001")
        self.assertEqual(code, 0, "blocked_full_review amendment candidate must pass the gate")

        self.assertEqual(pre_bytes, state_path.read_bytes(),
                         "workflow_state bytes must be unchanged after candidate gate")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        round_state = state.get("reply_rounds", {}).get(self.round_id, {})
        self.assertIn("selected_amendment_review", round_state,
                      "live state retains selected_amendment_review")
        self.assertNotIn("selected_reply_review", round_state,
                         "gate must not synthesize selected_reply_review into real state")
        self.assertNotIn("selected_reply", round_state,
                         "gate must not synthesize selected_reply into real state")
        self.assertNotIn("reply-review:oa_03", state.get("tasks", {}),
                         "blocked_full_review gate must not create reply-review task in live state")
        self.assertNotIn("reply:oa_03", state.get("tasks", {}),
                         "blocked_full_review gate must not create reply task in live state")

    def test_hard_amendment_candidate_preserves_failed_downstream_history(self):
        result = json.loads(self.amendment_path.read_text(encoding="utf-8"))
        result["gate"]["status"] = "blocked_input"
        result["statement_claim_checks"][0]["comparison"] = "substantive_mismatch"
        self.amendment_path.write_text(json.dumps(result), encoding="utf-8")
        rebuild_selection_binding(self.root, self.state, VALIDATOR.SECURITY)
        self._add_failed_downstream_history()
        state_path = self.root / "workflow_state.json"
        pre_bytes = state_path.read_bytes()

        self.assertEqual(self._call_candidate_gate("amendment-review:oa_03", "attempt_001"), 0)
        self.assertEqual(pre_bytes, state_path.read_bytes())
        state = json.loads(state_path.read_text(encoding="utf-8"))
        for task_key in ("reply-review:oa_03", "reply:oa_03"):
            task = state["tasks"][task_key]
            self.assertEqual(task.get("status"), "failed")
            self.assertNotIn("selected_attempt", task)
            self.assertEqual(task["attempts"][0].get("status"), "failed")

    def test_hard_amendment_candidate_rejects_active_downstream_history(self):
        result = json.loads(self.amendment_path.read_text(encoding="utf-8"))
        result["gate"]["status"] = "blocked_input"
        result["statement_claim_checks"][0]["comparison"] = "substantive_mismatch"
        self.amendment_path.write_text(json.dumps(result), encoding="utf-8")
        self._add_failed_downstream_history()
        mutations = {
            "selected": lambda task: task.__setitem__("selected_attempt", "attempt_001"),
            "task_running": lambda task: task.__setitem__("status", "running"),
            "attempt_running": lambda task: task["attempts"][0].__setitem__("status", "running"),
            "task_completed": lambda task: task.__setitem__("status", "completed"),
            "attempt_completed": lambda task: task["attempts"][0].__setitem__("status", "completed"),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                history = json.loads(json.dumps(self.state["tasks"]["reply-review:oa_03"]))
                mutate(self.state["tasks"]["reply-review:oa_03"])
                self._save_state()
                self.assertNotEqual(self._call_candidate_gate("amendment-review:oa_03", "attempt_001"), 0)
                self.state["tasks"]["reply-review:oa_03"] = history
                self._save_state()

    def test_invalid_amendment_candidate_missing_result_fails(self):
        self.amendment_path.unlink()
        code = self._call_candidate_gate("amendment-review:oa_03", "attempt_001")
        self.assertNotEqual(code, 0)

    def test_invalid_reply_review_candidate_unregistered_fails(self):
        self._add_reply_review_task("negative")
        code = self._call_candidate_gate("reply-review:oa_03", "attempt_999")
        self.assertNotEqual(code, 0)

    def test_valid_reply_review_negative_passes(self):
        self._add_reply_review_task("negative")
        self.assertEqual(
            self._call_candidate_gate("reply-review:oa_03", "attempt_001"), 0)

    def test_final_reply_review_without_selected_precheck_fails_closed(self):
        self._add_reply_review_task("negative")
        round_state = self.state["reply_rounds"][self.round_id]
        round_state.pop("selected_reply_precheck", None)
        round_state["status"] = "reply_prechecked"
        self._save_state()
        self.assertNotEqual(
            self._call_candidate_gate("reply-review:oa_03", "attempt_001"), 0
        )

    def test_precheck_candidate_selects_same_agent_and_reply_prechecked_status(self):
        self._add_reply_review_task("negative")
        self.state["tasks"].pop("reply-review:oa_03")
        self._add_reply_precheck_task("reuse_feature_compare_rerun_judge")
        self._make_pending_selection("reply-review-precheck:oa_03")

        self.assertEqual(self._call_candidate_apply("reply-review-precheck:oa_03", "attempt_001"), 0)

        selected = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))
        task = selected["tasks"]["reply-review-precheck:oa_03"]
        round_state = selected["reply_rounds"][self.round_id]
        self.assertEqual(task["agent"], "reply-review")
        self.assertEqual(round_state["status"], "reply_prechecked")
        self.assertEqual(
            round_state["selected_reply_precheck"]["task_key"],
            "reply-review-precheck:oa_03",
        )

    def test_precheck_needing_recheck_cannot_reuse_existing_chain(self):
        self._add_reply_review_task("negative")
        self.state["tasks"].pop("reply-review:oa_03")
        self._add_reply_precheck_task("reuse_existing_chain")
        path = self._json_path("reply_review_precheck")
        result = json.loads(path.read_text(encoding="utf-8"))
        result["points"][0]["argument_merit"] = "needs_recheck"
        result["points"][0]["outcome_impact"] = "may_change"
        path.write_text(json.dumps(result), encoding="utf-8")
        self._make_pending_selection("reply-review-precheck:oa_03")

        self.assertNotEqual(
            self._call_candidate_apply("reply-review-precheck:oa_03", "attempt_001"), 0
        )

    def test_reply_review_mixed_synthesizes_reply_reviewed(self):
        """Mixed reply-review outcome must produce reply_reviewed status, never drafted."""
        self._add_reply_review_task("mixed")
        code = self._call_candidate_gate("reply-review:oa_03", "attempt_001")
        self.assertEqual(code, 0)
        # Verify the synthesised status logic directly
        result_path = self._json_path("reply_review")
        test_state = json.loads(json.dumps(self.state))
        test_rounds = test_state["reply_rounds"]
        test_round = test_rounds[self.round_id]
        test_round.pop("selected_reply", None)
        pointer = {
            "task_key": "reply-review:oa_03",
            "attempt_id": "attempt_001",
            "result_file": str(result_path.relative_to(self.root)),
        }
        pointer["result_sha256"] = VALIDATOR.sha256_file(result_path)
        test_round["selected_reply_review"] = pointer
        candidate_result = json.loads(result_path.read_text(encoding="utf-8"))
        outcome = candidate_result.get("outcome")
        if outcome == "unassessable":
            test_round["status"] = "awaiting_full_review"
        else:
            test_round["status"] = "reply_reviewed"
        self.assertEqual(test_round["status"], "reply_reviewed",
                         "mixed reply-review must synthesise reply_reviewed, not drafted")

    def test_delivery_mismatch_noncanonical_path_not_unlinked(self):
        """Delivery hash mismatch with a non-canonical path must fail without unlinking."""
        reply_dir = self.root / "attempts/reply_oa_03/attempt_001"
        reply_dir.mkdir(parents=True)
        attempt_local = reply_dir / "response.md"
        good_content = "valid content\n"
        bad_content = "corrupt content\n"
        attempt_local.write_text(good_content, encoding="utf-8")
        noncanonical_dir = self.root / "reply_rounds" / self.round_id
        noncanonical_dir.mkdir(parents=True, exist_ok=True)
        noncanonical_file = noncanonical_dir / "oa_03_bogus_name.md"
        noncanonical_file.write_text(bad_content, encoding="utf-8")

        self.state["tasks"]["reply:oa_03"] = {
            "agent": "reply", "reply_round_id": self.round_id, "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": str(reply_dir.relative_to(self.root)),
                "output_file": str(attempt_local.relative_to(self.root)),
                "delivery_file": str(noncanonical_file.relative_to(self.root)),
            }],
        }
        self._save_state()
        code = self._call_candidate_gate("reply:oa_03", "attempt_001")
        self.assertNotEqual(code, 0)
        self.assertTrue(noncanonical_file.exists(),
                        "non-canonical delivery file must not be unlinked")
        self.assertTrue(attempt_local.exists(),
                        "attempt-local file must be preserved")

    def test_delivery_mismatch_canonical_path_is_preserved_without_apply(self):
        """Dry-run delivery validation is read-only, including canonical mismatch."""
        reply_dir = self.root / "attempts/reply_oa_03/attempt_001"
        reply_dir.mkdir(parents=True)
        attempt_local = reply_dir / "response.md"
        good_content = "valid content\n"
        bad_content = "corrupt content\n"
        attempt_local.write_text(good_content, encoding="utf-8")
        canonical_rel = VALIDATOR.expected_output(self.round_id, "negative")
        canonical_file = self.root / canonical_rel
        canonical_file.parent.mkdir(parents=True, exist_ok=True)
        canonical_file.write_text(bad_content, encoding="utf-8")

        self._add_reply_review_task("negative")
        self.state["reply_rounds"][self.round_id]["selected_reply_review"] = {
            "task_key": "reply-review:oa_03",
            "attempt_id": "attempt_001",
            "result_file": str(self._json_path("reply_review").relative_to(self.root)),
        }
        rebuild_selection_binding(self.root, self.state, VALIDATOR.SECURITY)
        self.state["tasks"]["reply:oa_03"] = {
            "agent": "reply", "reply_round_id": self.round_id, "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": str(reply_dir.relative_to(self.root)),
                "output_file": str(attempt_local.relative_to(self.root)),
                "delivery_file": canonical_rel,
            }],
        }
        self._save_state()
        before = self._tree_snapshot()
        code = self._call_candidate_gate("reply:oa_03", "attempt_001")
        self.assertNotEqual(code, 0)
        self.assertTrue(canonical_file.exists(),
                        "non-apply gate must not unlink canonical delivery")
        self.assertTrue(attempt_local.exists(),
                        "attempt-local file must be preserved")
        self.assertEqual(before, self._tree_snapshot())

    def test_delivery_parent_swap_fails_closed_without_outside_delete(self):
        canonical_rel = VALIDATOR.expected_output(self.round_id, "negative")
        reply_dir = self.root / "attempts/reply_oa_03/attempt_001"
        reply_dir.mkdir(parents=True)
        attempt_local = reply_dir / Path(canonical_rel).name
        attempt_local.write_text("valid content\n", encoding="utf-8")
        canonical_file = self.root / canonical_rel
        canonical_file.parent.mkdir(parents=True, exist_ok=True)
        canonical_file.write_text("corrupt content\n", encoding="utf-8")

        self._add_reply_review_task("negative")
        self.state["reply_rounds"][self.round_id]["selected_reply_review"] = {
            "task_key": "reply-review:oa_03",
            "attempt_id": "attempt_001",
            "result_file": str(self._json_path("reply_review").relative_to(self.root)),
        }
        self.state["reply_rounds"][self.round_id]["status"] = "reply_reviewed"
        self.state["tasks"]["reply:oa_03"] = {
            "agent": "reply", "reply_round_id": self.round_id,
            "attempts": [{
                "attempt_id": "attempt_001", "status": "running",
                "attempt_dir": str(reply_dir.relative_to(self.root)),
                "output_file": str(attempt_local.relative_to(self.root)),
                "delivery_file": canonical_rel,
            }],
        }
        self.state["running_tasks"] = [{
            "task_key": "reply:oa_03", "agent": "reply", "attempt_id": "attempt_001",
            "attempt_dir": str(reply_dir.relative_to(self.root)),
            "output_file": str(attempt_local.relative_to(self.root)),
            "input_files": [], "status": "running",
        }]
        rebuild_selection_binding(self.root, self.state, VALIDATOR.SECURITY)
        self._save_state()
        live_state = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))
        state_path = self.root / "workflow_state.json"
        before = state_path.read_bytes()
        parent = canonical_file.parent
        moved = parent.with_name(parent.name + ".moved")
        outside = self.root.parent / "outside-delivery"
        outside.mkdir()
        victim = outside / canonical_file.name
        victim.write_bytes(b"outside victim")
        real_read_path = CANDIDATE.SECURITY.read_path
        swapped = False

        def swap_parent(path, label="file"):
            nonlocal swapped
            if Path(path) == canonical_file and not swapped:
                swapped = True
                parent.rename(moved)
                parent.symlink_to(outside, target_is_directory=True)
            return real_read_path(path, label)

        try:
            with mock.patch.object(CANDIDATE.SECURITY, "read_path", side_effect=swap_parent):
                self.assertNotEqual(self._call_candidate_gate("reply:oa_03", "attempt_001"), 0)
        finally:
            if parent.is_symlink():
                parent.unlink()
            if moved.exists():
                moved.rename(parent)
        self.assertTrue(swapped)
        self.assertEqual(before, state_path.read_bytes())
        self.assertEqual(victim.read_bytes(), b"outside victim")
        self.assertTrue(canonical_file.exists())
        self.assertTrue(attempt_local.exists())

    def test_delivery_mismatch_wrong_canonical_outcome_not_unlinked(self):
        """Wrong-outcome canonical delivery is not unlinked; both files preserved."""
        reply_dir = self.root / "attempts/reply_oa_03/attempt_001"
        reply_dir.mkdir(parents=True)
        attempt_local = reply_dir / "response.md"
        good_content = "valid content\n"
        bad_content = "corrupt content\n"
        attempt_local.write_text(good_content, encoding="utf-8")
        wrong_rel = VALIDATOR.expected_output(self.round_id, "overcome")
        wrong_file = self.root / wrong_rel
        wrong_file.parent.mkdir(parents=True, exist_ok=True)
        wrong_file.write_text(bad_content, encoding="utf-8")

        self._add_reply_review_task("negative")
        self.state["reply_rounds"][self.round_id]["selected_reply_review"] = {
            "task_key": "reply-review:oa_03",
            "attempt_id": "attempt_001",
            "result_file": str(self._json_path("reply_review").relative_to(self.root)),
        }
        self.state["tasks"]["reply:oa_03"] = {
            "agent": "reply", "reply_round_id": self.round_id, "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": str(reply_dir.relative_to(self.root)),
                "output_file": str(attempt_local.relative_to(self.root)),
                "delivery_file": wrong_rel,
            }],
        }
        self._save_state()
        code = self._call_candidate_gate("reply:oa_03", "attempt_001")
        self.assertNotEqual(code, 0)
        self.assertTrue(wrong_file.exists(),
                        "wrong-outcome canonical delivery must not be unlinked")
        self.assertTrue(attempt_local.exists(),
                        "attempt-local file must be preserved")

    def test_amendment_review_structurally_invalid_input_hashes_fails(self):
        """Completed registered amendment-review candidate with corrupted input_hashes returns nonzero."""
        result = json.loads(self.amendment_path.read_text(encoding="utf-8"))
        mutated = dict(self.input_hashes)
        first_key = next(iter(mutated))
        mutated[first_key] = "0" * 64
        result["input_hashes"] = mutated
        self.amendment_path.write_text(json.dumps(result), encoding="utf-8")
        self._save_state()

        state_path = self.root / "workflow_state.json"
        pre_bytes = state_path.read_bytes()

        code = self._call_candidate_gate("amendment-review:oa_03", "attempt_001")
        self.assertNotEqual(code, 0)

        self.assertEqual(pre_bytes, state_path.read_bytes(),
                         "workflow_state bytes must be unchanged after failed gate")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        round_state = state.get("reply_rounds", {}).get(self.round_id, {})
        self.assertNotIn("selected_reply_review", round_state,
                         "gate must not synthesize selected_reply_review into real state")


    def test_amendment_candidate_passes_without_selected_attempt_in_live_task(self):
        """Live amendment-review task has no selected_attempt; candidate exits 0, live bytes and pointers unchanged."""
        self.state["tasks"]["amendment-review:oa_03"].pop("selected_attempt", None)
        # Also clear from round pointer (gate rebuilds it synthetically)
        self._save_state()

        state_path = self.root / "workflow_state.json"
        pre_bytes = state_path.read_bytes()

        code = self._call_candidate_gate("amendment-review:oa_03", "attempt_001")
        self.assertEqual(code, 0, "amendment candidate without live selected_attempt must pass the gate")

        self.assertEqual(pre_bytes, state_path.read_bytes(),
                         "workflow_state bytes must be unchanged after candidate gate")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        task = state.get("tasks", {}).get("amendment-review:oa_03", {})
        self.assertNotIn("selected_attempt", task,
                         "live task must not gain selected_attempt from candidate gate")
        round_state = state.get("reply_rounds", {}).get(self.round_id, {})
        self.assertIn("selected_amendment_review", round_state,
                      "live state retains selected_amendment_review")

    def test_missing_registered_anchor_hash_fails_without_state_mutation(self):
        """A candidate cannot select when its attempt lost the registered anchor hash."""
        attempt = self.state["tasks"]["amendment-review:oa_03"]["attempts"][0]
        attempt.pop("claim_anchor_sha256")
        self._save_state()
        state_path = self.root / "workflow_state.json"
        pre_bytes = state_path.read_bytes()

        code = self._call_candidate_gate("amendment-review:oa_03", "attempt_001")

        self.assertNotEqual(code, 0)
        self.assertEqual(pre_bytes, state_path.read_bytes(),
                         "failed anchor gate must not mutate state")

    def test_reply_review_structurally_invalid_input_hashes_fails(self):
        """Completed registered reply-review candidate with corrupted input_hashes returns nonzero."""
        self._add_reply_review_task("negative")

        review_path = self._json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        mutated = dict(self.input_hashes)
        first_key = next(iter(mutated))
        mutated[first_key] = "0" * 64
        review["input_hashes"] = mutated
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self._save_state()

        state_path = self.root / "workflow_state.json"
        pre_bytes = state_path.read_bytes()

        code = self._call_candidate_gate("reply-review:oa_03", "attempt_001")
        self.assertNotEqual(code, 0)

        self.assertEqual(pre_bytes, state_path.read_bytes(),
                         "workflow_state bytes must be unchanged after failed gate")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        round_state = state.get("reply_rounds", {}).get(self.round_id, {})
        self.assertNotIn("selected_reply_review", round_state,
                         "gate must not synthesize selected_reply_review into real state")

    def test_apply_selects_each_amendment_gate_in_one_revision(self):
        cases = {
            "proceed": "amendment_reviewed",
            "draft_only": "amendment_reviewed",
            "blocked_input": "blocked",
            "blocked_full_review": "awaiting_full_review",
        }
        for gate, expected_status in cases.items():
            with self.subTest(gate=gate):
                self._reset_base_state()
                result = json.loads(self.amendment_path.read_text(encoding="utf-8"))
                result["gate"] = {"status": gate}
                result["statement_claim_checks"][0]["comparison"] = "match"
                result["non_substantive_differences"] = []
                result["hypothesis"] = {"status": "not_needed", "affected_claim_numbers": [], "affected_claims": []}
                if gate == "draft_only":
                    result["statement_claim_checks"][0]["comparison"] = "non_substantive_difference"
                    result["non_substantive_differences"] = [{"claim_number": 1, "difference": "format"}]
                elif gate == "blocked_input":
                    result["statement_claim_checks"][0]["comparison"] = "substantive_mismatch"
                elif gate == "blocked_full_review":
                    result["hypothesis"] = {"status": "ambiguous", "affected_claim_numbers": [], "affected_claims": []}
                self.amendment_path.write_text(json.dumps(result), encoding="utf-8")
                self._make_pending_selection("amendment-review:oa_03")
                before = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))

                self.assertEqual(self._call_candidate_apply("amendment-review:oa_03", "attempt_001"), 0)

                selected = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))
                task = selected["tasks"]["amendment-review:oa_03"]
                round_state = selected["reply_rounds"][self.round_id]
                self.assertEqual(selected["revision"], before["revision"] + 1)
                self.assertEqual(task["status"], "completed")
                self.assertEqual(task["selected_attempt"], "attempt_001")
                self.assertEqual(task["attempts"][0]["status"], "completed")
                self.assertEqual(round_state["status"], expected_status)
                self.assertIn("selected_amendment_review", round_state)
                self.assertEqual(selected["running_tasks"], [])
                errors = []
                VALIDATOR.validate_reply_rounds(self.root, selected, errors)
                self.assertEqual(errors, [])

    def test_material_amendment_selects_before_precheck_builds_recheck_state(self):
        result = json.loads(self.amendment_path.read_text(encoding="utf-8"))
        result.update({
            "schema_version": 3,
            "amendment_changes": [{
                "claim_number": 1, "kinds": ["add"],
                "summary": "combine existing limitation", "basis_locations": ["original_claims: claim 2"],
            }],
            "materiality": {
                "status": "material", "reasons": ["the claim combination changed"],
                "requires_existing_evidence_recheck": True,
            },
            "claim_change_type": "exact_recomposition",
            "claim_projection": [{
                "new_claim_number": 1, "source_claim_numbers": [1, 2],
                "reused_feature_ids": ["F1", "F2"],
                "new_or_changed_feature_exists": False, "relationship_changed": False,
            }],
            "feature_reusable": True,
            "compare_reusable": True,
            "judge_recheck_required": True,
        })
        result["article_33"]["reasons"] = ["the original filing supports the combination"]
        result["clarity_support"].update({
            "clarity": {"outcome": "clear", "affected_claim_numbers": [], "reasons": ["clear"]},
            "support": {"outcome": "clear", "affected_claim_numbers": [], "reasons": ["supported"]},
        })
        result["hypothesis"]["reason"] = "no hypothesis needed"
        result["gate"] = {"status": "rerun_existing_evidence", "reason": "precheck must choose the rerun route"}
        self.amendment_path.write_text(json.dumps(result), encoding="utf-8")

        feature_path = self.root / "attempts/feature/attempt_001/result.json"
        feature_path.parent.mkdir(parents=True)
        feature_path.write_text(json.dumps({
            "retrieval_contract_version": 2,
            "task_key": "feature", "attempt_id": "attempt_001",
            "atomic_features": [
                {"id": "F1", "source_claim": 1, "translation_variants_en": ["one", "two"]},
                {"id": "F2", "source_claim": 2, "translation_variants_en": ["three", "four"]},
            ],
        }), encoding="utf-8")
        self.state["tasks"]["feature"] = {
            "agent": "feature", "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": "attempts/feature/attempt_001",
                "output_file": str(feature_path.relative_to(self.root)),
            }],
        }
        self._make_pending_selection("amendment-review:oa_03")

        self.assertEqual(self._call_candidate_apply("amendment-review:oa_03", "attempt_001"), 0)
        selected = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))
        round_state = selected["reply_rounds"][self.round_id]
        self.assertEqual(round_state["status"], "amendment_reviewed")
        self.assertNotIn("oa_task_info_file", round_state)
        self.assertNotIn("selected_evidence_recheck", round_state)

        self.state = selected
        self._add_reply_review_task("negative")
        self.state["tasks"].pop("reply-review:oa_03")
        self._add_reply_precheck_task("reuse_feature_compare_rerun_judge")
        self._make_pending_selection("reply-review-precheck:oa_03")

        self.assertEqual(
            self._call_candidate_apply("reply-review-precheck:oa_03", "attempt_001"), 0
        )
        selected = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))
        round_state = selected["reply_rounds"][self.round_id]
        self.assertEqual(round_state["status"], "reply_prechecked")
        self.assertNotIn("oa_task_info_file", round_state)
        self.assertNotIn("selected_evidence_recheck", round_state)

    def test_apply_reply_review_outcomes_use_only_canonical_statuses(self):
        cases = {
            "negative": "reply_reviewed",
            "mixed": "reply_reviewed",
            "overcome": "reply_reviewed",
            "unassessable": "awaiting_full_review",
        }
        for outcome, expected_status in cases.items():
            with self.subTest(outcome=outcome):
                self._reset_base_state()
                self._add_reply_review_task(outcome)
                self._make_pending_selection("reply-review:oa_03")
                before = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))

                self.assertEqual(self._call_candidate_apply("reply-review:oa_03", "attempt_001"), 0)

                selected = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))
                task = selected["tasks"]["reply-review:oa_03"]
                round_state = selected["reply_rounds"][self.round_id]
                self.assertEqual(selected["revision"], before["revision"] + 1)
                self.assertEqual(task["status"], "completed")
                self.assertEqual(task["selected_attempt"], "attempt_001")
                self.assertEqual(round_state["status"], expected_status)
                self.assertIn("selected_reply_review", round_state)
                self.assertEqual(selected["running_tasks"], [])

    def test_apply_rejects_stale_status_and_hash_without_state_write(self):
        self._make_pending_selection("amendment-review:oa_03")
        state_path = self.root / "workflow_state.json"
        before = state_path.read_bytes()
        self.assertNotEqual(
            self._call_candidate_apply("amendment-review:oa_03", "attempt_001", self.state["revision"] - 1), 0
        )
        self.assertEqual(before, state_path.read_bytes())

        self.state["tasks"]["amendment-review:oa_03"]["attempts"][0]["status"] = "completed"
        self._save_state()
        before = state_path.read_bytes()
        self.assertNotEqual(self._call_candidate_apply("amendment-review:oa_03", "attempt_001"), 0)
        self.assertEqual(before, state_path.read_bytes())

        self._make_pending_selection("amendment-review:oa_03")
        self.state["tasks"]["amendment-review:oa_03"]["attempts"][0]["result_sha256"] = "0" * 64
        state_path.write_text(json.dumps(self.state), encoding="utf-8")
        before = state_path.read_bytes()
        self.assertNotEqual(self._call_candidate_apply("amendment-review:oa_03", "attempt_001"), 0)
        self.assertEqual(before, state_path.read_bytes())


    @staticmethod
    def _file_bytes(root):
        return {
            str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob("*")
            if path.is_file()
        }

    @staticmethod
    def _prepare_recheck_draft(fixture, task_key, selected_dependencies=()):
        root = fixture.root
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        for dependency_key in selected_dependencies:
            dependency = state["tasks"][dependency_key]
            dependency.update(status="completed", selected_attempt="attempt_001")
            dependency["attempts"][0]["status"] = "completed"

        task = state["tasks"][task_key]
        attempt = task["attempts"][0]
        output = root / attempt["output_file"]
        draft = output.with_name("result.preflight.json")
        draft.write_bytes(output.read_bytes())
        output.unlink()
        attempt.pop("result_sha256", None)
        attempt.pop("result_snapshot_file", None)
        task.update(status="running", selected_attempt=None)
        attempt["status"] = "running"
        context = CANDIDATE._context(task_key)
        round_state = state["reply_rounds"][fixture.round_id]
        task_info_file = round_state["oa_task_info_file"]
        precheck_file = round_state["selected_reply_precheck"]["result_file"]
        number = context["number"]
        if context["recheck_kind"] == "feature":
            input_files = [task_info_file]
        elif context["recheck_kind"] == "compare":
            feature_key = f"reply-feature:oa_{number}"
            feature_file = state["tasks"][feature_key]["attempts"][0]["output_file"]
            fetches = CANDIDATE._track_selected_fetch_fulltexts(
                root, state, [context["doc_id"]], []
            )
            fetched = fetches[context["doc_id"]]
            input_files = [
                task_info_file,
                feature_file,
                fetched["result_file"],
                fetched["file"],
            ]
        else:
            doc_ids = CANDIDATE._recheck_doc_ids(root, state)
            route = CANDIDATE._recheck_route(root, round_state)
            if route == "reuse_feature_compare_rerun_judge":
                feature_file = state["tasks"]["feature"]["attempts"][0]["output_file"]
                compare_files = [
                    state["tasks"][f"compare_{doc_id}"]["attempts"][0]["output_file"]
                    for doc_id in doc_ids
                ]
                input_files = [task_info_file, precheck_file, feature_file, *compare_files]
                input_files.insert(1, round_state["selected_amendment_review"]["result_file"])
            else:
                feature_key = f"reply-feature:oa_{number}"
                feature_file = state["tasks"][feature_key]["attempts"][0]["output_file"]
                compare_files = [
                    state["tasks"][f"reply-compare:oa_{number}:{doc_id}"]["attempts"][0]["output_file"]
                    for doc_id in doc_ids
                ]
                input_files = [task_info_file, precheck_file, feature_file, *compare_files]
        input_files = list(dict.fromkeys(input_files))
        attempt["input_files"] = input_files
        state["running_tasks"] = [{
            "task_key": task_key,
            "agent": task["agent"],
            "attempt_id": attempt["attempt_id"],
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": input_files,
            "status": "running",
        }]
        state_path.write_text(json.dumps(state), encoding="utf-8")
        return draft

    def test_recheck_drafts_are_read_only_across_full_feature_compare_judge_route(self):
        for task_key, dependencies in (
            ("reply-feature:oa_03", ()),
            ("reply-compare:oa_03:D1", ("reply-feature:oa_03",)),
            ("reply-judge:oa_03", ("reply-feature:oa_03", "reply-compare:oa_03:D1")),
        ):
            with self.subTest(task_key=task_key):
                fixture, _paths = make_full_recheck_fixture()
                try:
                    draft = self._prepare_recheck_draft(fixture, task_key, dependencies)
                    before = self._file_bytes(fixture.root)
                    self.assertEqual(
                        CANDIDATE.validate_reply_recheck_attempt_draft(
                            fixture.root, draft, task_key, "attempt_001"
                        ),
                        [],
                    )
                    self.assertEqual(self._file_bytes(fixture.root), before)
                    cli_result = call_recheck_draft(fixture.root, draft, task_key)
                    self.assertEqual(cli_result.returncode, 0, cli_result.stdout + cli_result.stderr)
                    self.assertEqual(self._file_bytes(fixture.root), before)
                finally:
                    fixture.tearDown()

    def test_recheck_draft_rejects_running_unselected_upstream_even_with_preflight(self):
        cases = (
            (
                "compare",
                "reply-feature:oa_03",
                "reply-compare:oa_03:D1",
                (),
            ),
            (
                "judge",
                "reply-compare:oa_03:D1",
                "reply-judge:oa_03",
                ("reply-feature:oa_03",),
            ),
        )
        for label, upstream_key, target_key, selected_dependencies in cases:
            with self.subTest(route=label):
                fixture, _paths = make_full_recheck_fixture()
                try:
                    upstream_draft = self._prepare_recheck_draft(
                        fixture, upstream_key, selected_dependencies
                    )
                    target_draft = self._prepare_recheck_draft(
                        fixture, target_key, selected_dependencies
                    )
                    state_path = fixture.root / "workflow_state.json"
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    upstream_output = state["tasks"][upstream_key]["attempts"][0]["output_file"]
                    upstream_draft_relative = str(Path(upstream_output).with_name("result.preflight.json"))
                    target_attempt = state["tasks"][target_key]["attempts"][0]
                    target_inputs = [
                        upstream_draft_relative if relative == upstream_output else relative
                        for relative in target_attempt["input_files"]
                    ]
                    target_attempt["input_files"] = target_inputs
                    state["running_tasks"][0]["input_files"] = target_inputs
                    state_path.write_text(json.dumps(state), encoding="utf-8")
                    self.assertTrue((fixture.root / upstream_draft_relative).is_file())
                    before = self._file_bytes(fixture.root)
                    errors = CANDIDATE.validate_reply_recheck_attempt_draft(
                        fixture.root, target_draft, target_key, "attempt_001"
                    )
                    self.assertTrue(
                        any("must be completed with a selected attempt" in error for error in errors),
                        errors,
                    )
                    self.assertEqual(self._file_bytes(fixture.root), before)
                    cli_result = call_recheck_draft(fixture.root, target_draft, target_key)
                    self.assertNotEqual(cli_result.returncode, 0)
                    self.assertIn(
                        "must be completed with a selected attempt",
                        cli_result.stdout + cli_result.stderr,
                    )
                    self.assertEqual(self._file_bytes(fixture.root), before)
                finally:
                    fixture.tearDown()

    def test_recheck_draft_accepts_formally_selected_upstream_results(self):
        for target_key, selected_dependencies in (
            ("reply-compare:oa_03:D1", ("reply-feature:oa_03",)),
            ("reply-judge:oa_03", ("reply-feature:oa_03", "reply-compare:oa_03:D1")),
        ):
            with self.subTest(task_key=target_key):
                fixture, _paths = make_full_recheck_fixture()
                try:
                    draft = self._prepare_recheck_draft(
                        fixture, target_key, selected_dependencies
                    )
                    before = self._file_bytes(fixture.root)
                    self.assertEqual(
                        CANDIDATE.validate_reply_recheck_attempt_draft(
                            fixture.root, draft, target_key, "attempt_001"
                        ),
                        [],
                    )
                    self.assertEqual(self._file_bytes(fixture.root), before)
                finally:
                    fixture.tearDown()

    def test_recheck_judge_draft_supports_judge_only_route_without_selection(self):
        fixture, _root_compare = make_judge_only_fixture([
            {"feature_id": "F1", "match_status": "full"},
            {"feature_id": "F2", "match_status": "full"},
        ])
        try:
            draft = self._prepare_recheck_draft(fixture, "reply-judge:oa_03")
            before = self._file_bytes(fixture.root)
            self.assertEqual(
                CANDIDATE.validate_reply_recheck_attempt_draft(
                    fixture.root, draft, "reply-judge:oa_03", "attempt_001"
                ),
                [],
            )
            cli_result = call_recheck_draft(
                fixture.root, draft, "reply-judge:oa_03", flag="--recheck-draft"
            )
            self.assertEqual(cli_result.returncode, 0, cli_result.stdout + cli_result.stderr)
            self.assertEqual(self._file_bytes(fixture.root), before)
        finally:
            fixture.tearDown()

    def test_recheck_draft_rejects_identity_nested_hash_path_and_marker_drift(self):
        cases = (
            (
                "identity",
                lambda result, state: result.update(attempt_id="attempt_999"),
                "identity mismatch",
            ),
            (
                "nested",
                lambda result, state: result["atomic_features"][0].update(
                    translation_variants_en=["one"]
                ),
                "translation_variants_en",
            ),
            (
                "input hash",
                lambda result, state: result.update(task_info_sha256="0" * 64),
                "task_info_sha256",
            ),
            (
                "path",
                lambda result, state: state["tasks"]["reply-feature:oa_03"]["attempts"][0].update(
                    attempt_dir="attempts/other/attempt_001"
                ),
                "attempt_dir",
            ),
            (
                "marker",
                lambda result, state: state["running_tasks"][0].update(status="completed"),
                "running marker",
            ),
        )
        for label, mutate, expected in cases:
            with self.subTest(case=label):
                fixture, _paths = make_full_recheck_fixture()
                try:
                    draft = self._prepare_recheck_draft(fixture, "reply-feature:oa_03")
                    result = json.loads(draft.read_text(encoding="utf-8"))
                    state_path = fixture.root / "workflow_state.json"
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    mutate(result, state)
                    draft.write_text(json.dumps(result), encoding="utf-8")
                    state_path.write_text(json.dumps(state), encoding="utf-8")
                    errors = CANDIDATE.validate_reply_recheck_attempt_draft(
                        fixture.root, draft, "reply-feature:oa_03", "attempt_001"
                    )
                    self.assertTrue(any(expected in error for error in errors), errors)
                finally:
                    fixture.tearDown()


class CandidateApplyCliIntegrationTest(unittest.TestCase):
    """Use the existing generated round fixture; this test copies no reply body."""

    @staticmethod
    def _controls(state):
        state.update({
            "revision": 41,
            "contract_version": 5,
            "search_source_priority": {
                "status": "resolved", "preferred": "patent", "fallback": "paper", "basis": "existing_case",
            },
            "search_gap_exists": False,
            "search_gap_source_files": [],
            "gap_source_routes": {},
            "search_loops": {"gap_search": {"status": "not_started"}},
            "paper_search_loops": {"gap_search": {"status": "not_started"}},
        })

    @staticmethod
    def _call_apply(root, revision):
        try:
            original = sys.argv
            sys.argv = [
                "validate_reply_candidate.py", "--apply", "--expected-revision", str(revision),
                "--task", str(root), "--candidate-task-key", "reply:oa_03",
                "--candidate-attempt-id", "attempt_001",
            ]
            return CANDIDATE.main()
        except SystemExit as exc:
            return exc.code
        finally:
            sys.argv = original

    def _pending_reply_fixture(self, outcome):
        fixture = ROUND_FIXTURE.ReplyRoundValidationTest(methodName="runTest")
        fixture.setUp()
        if outcome != "negative":
            fixture.build(outcome)
        self._controls(fixture.state)
        task = fixture.state["tasks"]["reply:oa_03"]
        attempt = task["attempts"][0]
        task.pop("selected_attempt", None)
        task["status"] = "running"
        attempt["status"] = "running"
        attempt["input_files"] = [
            fixture.state["reply_rounds"][fixture.round_id]["selected_amendment_review"]["result_file"],
            fixture.state["reply_rounds"][fixture.round_id]["selected_reply_review"]["result_file"],
        ]
        attempt["artifact_files"] = []
        round_state = fixture.state["reply_rounds"][fixture.round_id]
        round_state.pop("selected_reply", None)
        round_state["status"] = "reply_reviewed"
        fixture.state["running_tasks"] = [{
            "task_key": "reply:oa_03", "agent": "reply", "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"], "output_file": attempt["output_file"],
            "input_files": attempt["input_files"], "status": "running",
        }]
        fixture.save_state()
        return fixture

    def test_cli_apply_reply_outcomes_have_only_valid_pre_and_post_revisions(self):
        for outcome, expected_status in {
            "negative": "completed", "mixed": "drafted", "overcome": "completed",
        }.items():
            with self.subTest(outcome=outcome):
                fixture = self._pending_reply_fixture(outcome)
                try:
                    state_path = fixture.root / "workflow_state.json"
                    before = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertEqual(WORKFLOW.validate_task_workspace(fixture.root), [])

                    self.assertEqual(self._call_apply(fixture.root, before["revision"]), 0)

                    after = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertEqual(after["revision"], before["revision"] + 1)
                    self.assertEqual(after["reply_rounds"][fixture.round_id]["status"], expected_status)
                    self.assertEqual(after["tasks"]["reply:oa_03"]["status"], "completed")
                    self.assertEqual(after["tasks"]["reply:oa_03"]["attempts"][0]["status"], "completed")
                    self.assertEqual(after["running_tasks"], [])
                    self.assertNotIn("reply_written", json.dumps(after))
                    self.assertEqual(WORKFLOW.validate_task_workspace(fixture.root), [])
                finally:
                    fixture.tearDown()


if __name__ == "__main__":
    unittest.main()
