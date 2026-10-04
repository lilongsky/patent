import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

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
WORKFLOW = load_module("validate_workflow_contract", "scripts/validate_workflow_contract.py")
CLAIM_ANCHOR = load_module("claim_anchor", "scripts/claim_anchor.py")


class ReplyRoundValidationTest(unittest.TestCase):
    def __init__(self, methodName="runTest", *, materialize_root_snapshots=True):
        super().__init__(methodName)
        self.materialize_root_snapshots = materialize_root_snapshots

    def test_unselected_failed_fetches_do_not_become_reply_evidence(self):
        for status in ("abandoned", "failed", "not_started"):
            with self.subTest(status=status):
                state = {"documents": {
                    "D1": {"selected_f_attempt": "attempt_001", "f_status": "completed",
                           "f_attempts": [{"attempt_id": "attempt_001", "fulltext_file": "attempts/fetch_D1/attempt_001/fulltext.md"}]},
                    "D2": {"selected_f_attempt": None, "f_status": status, "f_attempts": []},
                }}
                errors = []
                self.assertEqual(VALIDATOR.selected_prior_art_doc_ids(state, errors), {"D1"})
                self.assertEqual(errors, [])
                state["documents"]["D2"]["selected_f_attempt"] = "missing_attempt"
                errors = []
                VALIDATOR.selected_prior_art_doc_ids(state, errors)
                self.assertTrue(errors)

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
            "previous_office_action": (self.write_source(source, "oa.pdf", b"%PDF-1.7\nOA"), "user_file"),
            "applicant_statement": (self.write_source(source, "statement.pdf", b"%PDF-1.7\nreply"), "user_file"),
            "amended_claims": (self.write_source(source, "claims.txt", b"1. device"), "user_file"),
            "original_claims": (self.write_source(source, "original_claims.txt", b"1. device"), "user_file"),
            "original_description": (self.write_source(source, "description.txt", b"description"), "user_file"),
            "original_publication": (self.write_source(source, "publication.txt", b"published text"), "user_file"),
        }
        imported = PREPARER.prepare_inputs(self.root, "CN2024000001A", 3, inputs)
        self.manifest_file = imported["manifest_file"]
        self.manifest_sha = imported["manifest_sha256"]
        manifest = json.loads((self.root / self.manifest_file).read_text(encoding="utf-8"))
        self.input_hashes = {entry["role"]: entry["copy_sha256"] for entry in manifest["inputs"]}
        self.claims = [{"claim_number": 1, "type": "independent", "category": "device", "text": "1. device"}]
        self.case_document_tasks, self.case_document_pointers, self.case_document_files = self.make_case_documents(manifest)
        self.build("negative")

    def tearDown(self):
        PREPARER.WORKSPACE = self.original_workspace
        self.tempdir.cleanup()

    @staticmethod
    def write_source(source, name, content):
        path = source / name
        path.write_bytes(content)
        return path

    def json_path(self, kind):
        directory = self.root / "attempts" / f"{kind}_oa_03" / "attempt_001"
        directory.mkdir(parents=True, exist_ok=True)
        return directory / "result.json"

    def make_case_documents(self, manifest):
        tasks, pointers, files = {}, {}, {}
        for entry in manifest["inputs"]:
            role = entry["role"]
            attempt_dir = f"attempts/case_document_oa_03_{role}/attempt_001"
            artifact = self.root / attempt_dir / "artifacts/normalized.md"
            content = {
                "applicant_statement": "申请人意见\n权利要求1：1. device\n",
                "amended_claims": "1. device\n",
                "current_claims": "1. device\n",
            }.get(role, f"{role} normalized")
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
                    "evidence": "local header",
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

    def amendment(self):
        result = {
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
            "statement_complete_claim_numbers": [1],
            "non_substantive_differences": [],
            "materiality": {
                "status": "not_material", "reasons": [], "requires_existing_evidence_recheck": False,
            },
            "article_33": {"outcome": "clear", "affected_claim_numbers": [], "basis_files": []},
            "clarity_support": {"outcome": "clear", "affected_claim_numbers": [], "basis_files": []},
            "hypothesis": {"status": "not_needed", "affected_claim_numbers": [], "affected_claims": []},
            "gate": {"status": "proceed"},
        }
        # Build claim_anchors.json
        stmt_path = self.root / self.case_document_files["applicant_statement"]
        auth_role = "amended_claims" if "amended_claims" in self.case_document_files else "current_claims"
        auth_path = self.root / self.case_document_files[auth_role]
        anchor_payload = CLAIM_ANCHOR.build_anchor_payload(stmt_path, auth_path, self.root)
        anchor_dir = self.root / "attempts/amendment_review_oa_03/attempt_001"
        anchor_path = anchor_dir / "claim_anchors.json"
        anchor_path.unlink(missing_ok=True)  # mutable fixture only; production CLI never replaces anchors
        CLAIM_ANCHOR.write_atomically(anchor_path, anchor_payload)
        anchor_sha = VALIDATOR.sha256_file(anchor_path)
        result["claim_anchor_file"] = str(anchor_path.relative_to(self.root))
        result["claim_anchor_sha256"] = anchor_sha
        # Derive claim checks from anchor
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
        result["statement_claim_checks"] = checks
        return result

    def _rewrite_anchors(self, amendment):
        """Regenerate claim_anchors.json from current source files and update amendment."""
        stmt_path = self.root / self.case_document_files["applicant_statement"]
        auth_role = "amended_claims" if "amended_claims" in self.case_document_files else "current_claims"
        auth_path = self.root / self.case_document_files[auth_role]
        anchor_payload = CLAIM_ANCHOR.build_anchor_payload(stmt_path, auth_path, self.root)
        anchor_dir = self.root / "attempts/amendment_review_oa_03/attempt_001"
        anchor_path = anchor_dir / "claim_anchors.json"
        anchor_path.unlink(missing_ok=True)  # mutable fixture only; production CLI never replaces anchors
        CLAIM_ANCHOR.write_atomically(anchor_path, anchor_payload)
        amendment["claim_anchor_file"] = str(anchor_path.relative_to(self.root))
        amendment["claim_anchor_sha256"] = VALIDATOR.sha256_file(anchor_path)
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
        amendment["statement_complete_claim_numbers"] = [a["claim_number"] for a in anchor_payload["statement_complete_claim_anchors"]]
        amendment["statement_claim_checks"] = checks
        attempt = self.state["tasks"]["amendment-review:oa_03"]["attempts"][0]
        attempt["claim_anchor_file"] = amendment["claim_anchor_file"]
        attempt["claim_anchor_sha256"] = amendment["claim_anchor_sha256"]
        selected = self.state["reply_rounds"][self.round_id].get("selected_amendment_review")
        if isinstance(selected, dict):
            selected["claim_anchor_file"] = amendment["claim_anchor_file"]
            selected["claim_anchor_sha256"] = amendment["claim_anchor_sha256"]

    def review(self, amendment_path, outcome, precheck_file, precheck_sha):
        dispositions = {
            "negative": "negative", "mixed": "review_note", "overcome": "overcome", "unassessable": "unassessable",
        }
        disposition = dispositions[outcome]
        return {
            "schema_version": 2,
            "phase": "final",
            "route": "reuse_existing_chain",
            "task_key": "reply-review:oa_03",
            "attempt_id": "attempt_001",
            "reply_round_id": self.round_id,
            "notice_round": 3,
            "application_number": "CN2024000001A",
            "input_manifest_file": self.manifest_file,
            "input_manifest_sha256": self.manifest_sha,
            "input_hashes": self.input_hashes,
            "precheck_file": precheck_file,
            "precheck_sha256": precheck_sha,
            "basis_ids": ["ck-1"],
            "amendment_review_file": str(amendment_path.relative_to(self.root)),
            "amendment_review_sha256": hashlib.sha256(amendment_path.read_bytes()).hexdigest(),
            "prior_art_fulltext_files": ["attempts/fetch_D1_oa_03/attempt_001/artifacts/fulltext.md"],
            "outcome": outcome,
            "points": [{
                "point_id": 1,
                "basis_id": "ck-1",
                "challenge_status": "none",
                "used_in_prior_office_action": True,
                "argument_summary": "申请人主张",
                "claim_basis": "explicit",
                "argument_merit": "unsupported",
                "outcome_impact": "none",
                "chain_coverage": "covered",
            }],
            "reply_plan": [{
                "point_id": 1, "basis_id": "ck-1", "disposition": disposition,
                "assessment": {"kind": VALIDATOR.ASSESSMENT_KINDS[disposition], "text": "既有证据的逐点评估。"},
                "evidence_files": ["attempts/compare_D1_oa_03/attempt_001/result.json"],
            }],
            "common_knowledge": {"used_in_prior_office_action": True, "evidence_status": "presumed_established"},
            "common_knowledge_basis_results": [{
                "basis_id": "ck-1", "used_in_prior_office_action": True,
                "challenge_status": "none", "evidence_status": "presumed_established", "evidence_files": [],
            }],
            "uses_new_prior_art": False,
            "automatic_search": False,
            "existing_evidence_rechecked": False,
            "full_review_handoff": outcome == "unassessable",
        }

    def markdown(self, outcome):
        projection = "\n\n".join(VALIDATOR.derive_reply_legal_projection(judge_legal_conclusions(self.claims, allowable=outcome == "overcome")))
        if outcome == "negative":
            return """对申请人意见的答复

申请人认为：

（1）D1 未公开修改后特征。

对此，审查员答复如下：

针对（1）D1 和 D2 的已选中全文及比对结果已经说明该特征的技术启示。

""" + projection + "\n\n综上，申请人的意见不具有说服力。\n"
        if outcome == "mixed":
            return """对申请人意见的答复

申请人认为：

（1）D1 未公开修改后特征。

对此，审查员答复如下：

针对（1）【复核注：需补充前次通知书已采用常识基础的证据。】
""" + projection + "\n"
        return """申请人意见克服分析

针对现有审查证据，D1/D2 未能充分覆盖修改后的必要技术特征，现有理由不足以维持新颖性或创造性否定。
""" + projection + "\n"

    def build(self, outcome):
        for candidate in VALIDATOR.OUTPUT_NAMES:
            (self.root / VALIDATOR.expected_output(self.round_id, candidate)).unlink(missing_ok=True)
        amendment_path = self.json_path("amendment_review")
        amendment = self.amendment()
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        fetch_path = self.json_path("fetch_D1")
        fulltext = fetch_path.parent / "artifacts" / "fulltext.md"
        fulltext.parent.mkdir(parents=True, exist_ok=True)
        fulltext.write_text("selected D1 fulltext\n" + "\n".join(claim["text"] for claim in self.claims), encoding="utf-8")
        fetch_path.write_text(json.dumps({
            "task_key": "fetch_D1", "attempt_id": "attempt_001", "task_id": "CN2024000001A",
            "mode": "comparative_docs", "status": "success", "method": "existing_file",
            "file_path": str(fulltext.relative_to(self.root)), "char_count": len(fulltext.read_text(encoding="utf-8")),
            "attempts": [{"source": "existing_file", "status": "success"}], "error_code": None, "error": None,
            "batch_id": "fetch_D1", "doc_id": "D1", "source_round_id": "round_001",
            "search_goal": "novelty_search", "d_result_file": None, "publication_date": "20200101",
            "filing_date": "20190101", "priority_dates": ["20190101"], "has_formula": False, "formula_count": 0,
        }), encoding="utf-8")
        compare_path = self.json_path("compare_D1")
        compare_path.write_text(json.dumps({
            "task_key": "compare_D1", "attempt_id": "attempt_001", "doc_id": "D1",
            "basis_id": "ck-1",
            "selected_fulltext_file": str(fulltext.relative_to(self.root)),
            "selected_fulltext_sha256": hashlib.sha256(fulltext.read_bytes()).hexdigest(),
        }), encoding="utf-8")
        judge_path = self.root / "attempts/judge/attempt_001/result.json"
        judge_path.parent.mkdir(parents=True, exist_ok=True)
        judge_path.write_text(json.dumps({
            **judge_legal_conclusions(self.claims, allowable=outcome == "overcome"),
            "task_key": "judge", "attempt_id": "attempt_001", "closest_prior_art_id": "D1",
            "compare_result_files": [str(compare_path.relative_to(self.root))],
        }), encoding="utf-8")
        precheck_path = self.json_path("reply_review_precheck")
        precheck = {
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
            "amendment_review_file": str(amendment_path.relative_to(self.root)),
            "amendment_review_sha256": hashlib.sha256(amendment_path.read_bytes()).hexdigest(),
            "basis_ids": ["ck-1"],
            "points": [{
                "point_id": 1,
                "basis_id": "ck-1",
                "challenge_status": "none",
                "used_in_prior_office_action": True,
                "argument_summary": "申请人主张",
                "claim_basis": "explicit",
                "argument_merit": "unsupported",
                "outcome_impact": "none",
                "chain_coverage": "covered",
            }],
            "route": "reuse_existing_chain",
            "uses_new_prior_art": False,
            "automatic_search": False,
        }
        precheck_path.write_text(json.dumps(precheck), encoding="utf-8")
        precheck_file = str(precheck_path.relative_to(self.root))
        precheck_sha = hashlib.sha256(precheck_path.read_bytes()).hexdigest()
        review_path = self.json_path("reply_review")
        review_path.write_text(json.dumps(self.review(amendment_path, outcome, precheck_file, precheck_sha)), encoding="utf-8")
        state = {
            "tasks": {
                "fetch_D1": {
                    "agent": "fetch", "selected_attempt": "attempt_001", "attempts": [{
                        "attempt_id": "attempt_001", "status": "completed",
                        "attempt_dir": str(fetch_path.parent.relative_to(self.root)),
                        "output_file": str(fetch_path.relative_to(self.root)),
                    }],
                },
                "compare_D1": {
                    "agent": "compare", "selected_attempt": "attempt_001", "attempts": [{
                        "attempt_id": "attempt_001", "status": "completed",
                        "attempt_dir": str(compare_path.parent.relative_to(self.root)),
                        "output_file": str(compare_path.relative_to(self.root)),
                    }],
                },
                "reply-review-precheck:oa_03": {
                    "agent": "reply-review", "reply_round_id": self.round_id, "selected_attempt": "attempt_001", "attempts": [{
                        "attempt_id": "attempt_001", "status": "completed",
                        "attempt_dir": str(precheck_path.parent.relative_to(self.root)),
                        "output_file": str(precheck_path.relative_to(self.root)),
                    }],
                },
                "amendment-review:oa_03": {
                    "agent": "amendment-review", "reply_round_id": self.round_id, "selected_attempt": "attempt_001", "attempts": [{
                        "attempt_id": "attempt_001", "status": "completed",
                        "attempt_dir": str(amendment_path.parent.relative_to(self.root)),
                        "output_file": str(amendment_path.relative_to(self.root)),
                        "input_files": [amendment["claim_anchor_file"]],
                        "artifact_files": [amendment["claim_anchor_file"]],
                        "claim_anchor_file": amendment["claim_anchor_file"],
                        "claim_anchor_sha256": amendment["claim_anchor_sha256"],
                    }],
                },
                "reply-review:oa_03": {
                    "agent": "reply-review", "reply_round_id": self.round_id, "selected_attempt": "attempt_001", "attempts": [{
                        "attempt_id": "attempt_001", "status": "completed",
                        "attempt_dir": str(review_path.parent.relative_to(self.root)),
                        "output_file": str(review_path.relative_to(self.root)),
                    }],
                },
            },
            "reply_rounds": {
                self.round_id: {
                    "notice_round": 3,
                    "application_number": "CN2024000001A",
                    "status": "awaiting_full_review" if outcome == "unassessable" else ("drafted" if outcome == "mixed" else "completed"),
                    "input_manifest_file": self.manifest_file,
                    "input_manifest_sha256": self.manifest_sha,
                    "selected_case_documents": {role: dict(pointer) for role, pointer in self.case_document_pointers.items()},
                    "selected_amendment_review": {
                        "task_key": "amendment-review:oa_03", "attempt_id": "attempt_001",
                        "result_file": str(amendment_path.relative_to(self.root)),
                        "claim_anchor_file": amendment["claim_anchor_file"],
                        "claim_anchor_sha256": amendment["claim_anchor_sha256"],
                    },
                    "selected_reply_precheck": {
                        "task_key": "reply-review-precheck:oa_03", "attempt_id": "attempt_001",
                        "result_file": str(precheck_path.relative_to(self.root)),
                    },
                    "selected_reply_review": {
                        "task_key": "reply-review:oa_03", "attempt_id": "attempt_001",
                        "result_file": str(review_path.relative_to(self.root)),
                    },
                }
            },
        }
        state["tasks"].update(self.case_document_tasks)
        state["tasks"]["judge"] = {
            "agent": "judge", "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": str(judge_path.parent.relative_to(self.root)),
                "output_file": str(judge_path.relative_to(self.root)),
            }],
        }
        state["documents"] = {
            "D1": {
                "selected_f_attempt": "attempt_001",
                "f_attempts": [{
                    "attempt_id": "attempt_001",
                    "fulltext_file": str(fulltext.relative_to(self.root)),
                    "result_file": str(fetch_path.relative_to(self.root)),
                }],
            },
        }
        if outcome != "unassessable":
            delivery_file = VALIDATOR.expected_output(self.round_id, outcome)
            delivery = self.root / delivery_file
            delivery.parent.mkdir(parents=True, exist_ok=True)
            attempt_output_file = f"attempts/reply_oa_03/attempt_001/{Path(delivery_file).name}"
            attempt_output = self.root / attempt_output_file
            attempt_output.parent.mkdir(parents=True, exist_ok=True)
            content = self.markdown(outcome)
            attempt_output.write_text(content, encoding="utf-8")
            delivery.write_text(content, encoding="utf-8")
            result_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
            state["tasks"]["reply:oa_03"] = {
                "agent": "reply", "reply_round_id": self.round_id, "selected_attempt": "attempt_001", "attempts": [{
                    "attempt_id": "attempt_001", "status": "completed",
                    "attempt_dir": "attempts/reply_oa_03/attempt_001", "output_file": attempt_output_file,
                    "delivery_file": delivery_file, "result_sha256": result_sha,
                }],
            }
            state["reply_rounds"][self.round_id]["selected_reply"] = {
                "task_key": "reply:oa_03", "attempt_id": "attempt_001", "output_file": delivery_file,
                "attempt_output_file": attempt_output_file, "result_sha256": result_sha,
            }
        self.state = state
        self.save_state()
        return amendment_path, review_path

    def save_state(self, *, materialize_root_snapshots=None):
        if materialize_root_snapshots is None:
            materialize_root_snapshots = self.materialize_root_snapshots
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
                    attempt["result_sha256"] = hashlib.sha256((self.root / output_file).read_bytes()).hexdigest()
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
            for field in ("selected_amendment_review", "selected_reply_precheck", "selected_reply_review", "selected_reply"):
                pointer = round_state.get(field)
                if not isinstance(pointer, dict):
                    continue
                relative = pointer.get("result_file", pointer.get("output_file"))
                if isinstance(relative, str) and (self.root / relative).is_file():
                    pointer["result_sha256"] = hashlib.sha256((self.root / relative).read_bytes()).hexdigest()
            recheck = round_state.get("selected_evidence_recheck")
            if isinstance(recheck, dict):
                for pointer in [recheck.get("feature"), recheck.get("judge"), *(recheck.get("compares") or [])]:
                    if isinstance(pointer, dict) and isinstance(pointer.get("result_file"), str):
                        path = self.root / pointer["result_file"]
                        if path.is_file():
                            pointer["result_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        ensure_selection_snapshots(
            self.root,
            self.state,
            VALIDATOR.SECURITY,
            include_root=materialize_root_snapshots,
        )
        state_path = self.root / "workflow_state.json"
        state_path.write_text(json.dumps(self.state), encoding="utf-8")

    def errors(self):
        errors = []
        VALIDATOR.validate_reply_rounds(self.root, self.state, errors)
        return errors

    def rebuild_binding(self):
        amendment_path = self.json_path("amendment_review")
        precheck_path = self.root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
        if amendment_path.is_file() and precheck_path.is_file():
            precheck = json.loads(precheck_path.read_text(encoding="utf-8"))
            precheck["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
            precheck_path.write_text(json.dumps(precheck), encoding="utf-8")
            precheck_sha = hashlib.sha256(precheck_path.read_bytes()).hexdigest()
            review_path = self.json_path("reply_review")
            if review_path.is_file():
                review = json.loads(review_path.read_text(encoding="utf-8"))
                if "precheck_sha256" in review:
                    review["precheck_sha256"] = precheck_sha
                    review_path.write_text(json.dumps(review), encoding="utf-8")
            recheck = self.state.get("reply_rounds", {}).get(self.round_id, {}).get("selected_evidence_recheck", {})
            judge_pointer = recheck.get("judge") if isinstance(recheck, dict) else None
            judge_path = self.root / judge_pointer.get("result_file", "") if isinstance(judge_pointer, dict) else None
            if judge_path is not None and judge_path.is_file():
                judge = json.loads(judge_path.read_text(encoding="utf-8"))
                if "precheck_sha256" in judge:
                    judge["precheck_sha256"] = precheck_sha
                    judge_path.write_text(json.dumps(judge), encoding="utf-8")
        rebuild_selection_binding(self.root, self.state, VALIDATOR.SECURITY)
        (self.root / "workflow_state.json").write_text(json.dumps(self.state), encoding="utf-8")

    def test_negative_reply_with_selected_pointers_passes(self):
        self.assertEqual(self.errors(), [])

    def test_selected_case_document_pointer_requires_bound_artifact_hash(self):
        pointer = self.state["reply_rounds"][self.round_id]["selected_case_documents"]["amended_claims"]
        pointer.pop("file_sha256")
        self.assertTrue(any("file_sha256 must be SHA-256" in error for error in self.errors()))

    def test_selected_pointer_without_snapshot_is_rejected_without_path_fallback(self):
        pointer = self.state["reply_rounds"][self.round_id]["selected_amendment_review"]
        pointer.pop("result_snapshot_file")
        errors = self.errors()
        self.assertTrue(any("result_snapshot_file is required" in error for error in errors), errors)

    def test_selected_amendment_hash_does_not_reopen_original_after_snapshot_parse(self):
        amendment_path = self.json_path("amendment_review")
        swapped_bytes = json.dumps(
            json.loads(amendment_path.read_text(encoding="utf-8")),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        self.assertNotEqual(swapped_bytes, amendment_path.read_bytes())
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(swapped_bytes).hexdigest()
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()

        original_selected_named_json = VALIDATOR.selected_named_json
        attack = {"happened": False}

        def swap_original_after_snapshot_parse(*args, **kwargs):
            selected = original_selected_named_json(*args, **kwargs)
            if len(args) > 3 and args[3] == "selected_amendment_review":
                amendment_path.write_bytes(swapped_bytes)
                attack["happened"] = True
            return selected

        with mock.patch.object(VALIDATOR, "selected_named_json", side_effect=swap_original_after_snapshot_parse):
            errors = self.errors()
        self.assertTrue(attack["happened"])
        self.assertTrue(any("amendment_review_sha256 mismatch" in error for error in errors), errors)

    def test_selected_root_result_rejects_leaf_and_parent_symlinks(self):
        cases = (
            ("feature", "feature", "feature_leaf.json"),
            ("compare_D1", "compare", "compare_leaf.json"),
            ("judge", "judge", "judge_leaf.json"),
        )
        aliases = self.root / "aliases"
        aliases.mkdir()
        for task_key, agent, alias_name in cases:
            with self.subTest(path=alias_name):
                actual = self.root / "actual" / f"{task_key}.json"
                actual.parent.mkdir(parents=True, exist_ok=True)
                actual.write_text(json.dumps({"task_key": task_key, "attempt_id": "attempt_001"}), encoding="utf-8")
                alias = aliases / alias_name
                alias.symlink_to(actual)
                state = {"tasks": {task_key: {
                    "agent": agent, "reply_round_id": None, "selected_attempt": "attempt_001",
                    "attempts": [{
                        "attempt_id": "attempt_001", "status": "completed",
                        "attempt_dir": "aliases",
                        "output_file": str(alias.relative_to(self.root)),
                        "result_sha256": hashlib.sha256(actual.read_bytes()).hexdigest(),
                    }],
                }}}
                errors = []
                result, path, _result_hash = VALIDATOR.selected_root_result(self.root, state, task_key, agent, errors)
                self.assertIsNone(result)
                self.assertIsNone(path)
                self.assertTrue(any("untrusted symlink" in error for error in errors))

        target_dir = self.root / "actual_parent"
        target_dir.mkdir()
        actual = target_dir / "result.json"
        actual.write_text(json.dumps({"task_key": "parent", "attempt_id": "attempt_001"}), encoding="utf-8")
        parent_alias = aliases / "parent"
        parent_alias.symlink_to(target_dir, target_is_directory=True)
        state = {"tasks": {"parent": {
            "agent": "feature", "reply_round_id": None, "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": "aliases/parent",
                "output_file": "aliases/parent/result.json",
                "result_sha256": hashlib.sha256(actual.read_bytes()).hexdigest(),
            }],
        }}}
        errors = []
        result, path, _result_hash = VALIDATOR.selected_root_result(self.root, state, "parent", "feature", errors)
        self.assertIsNone(result)
        self.assertIsNone(path)
        self.assertTrue(any("untrusted symlink" in error for error in errors))

    def test_selected_root_result_rejects_output_outside_attempt_dir(self):
        actual = self.root / "attempts/feature/attempt_001/result.json"
        actual.parent.mkdir(parents=True, exist_ok=True)
        actual.write_text(
            json.dumps({"task_key": "feature", "attempt_id": "attempt_001"}),
            encoding="utf-8",
        )
        sibling = self.root / "attempts/feature/sibling/result.json"
        sibling.parent.mkdir(parents=True, exist_ok=True)
        sibling.write_bytes(actual.read_bytes())
        state = {"tasks": {"feature": {
            "agent": "feature", "reply_round_id": None, "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": "attempts/feature/attempt_001",
                "output_file": str(sibling.relative_to(self.root)),
                "result_sha256": hashlib.sha256(sibling.read_bytes()).hexdigest(),
            }],
        }}}
        errors: list[str] = []
        result, path, _result_hash = VALIDATOR.selected_root_result(
            self.root, state, "feature", "feature", errors
        )
        self.assertIsNone(result)
        self.assertIsNone(path)
        self.assertTrue(any("inside attempt_dir" in error for error in errors), errors)

        canonical = str(actual.relative_to(self.root))
        for output_file in (
            f"./{canonical}",
            canonical.replace("/attempt_001/result.json", "/attempt_001/./result.json"),
            canonical.replace("attempts/feature", "attempts//feature"),
            f"{canonical}/",
        ):
            with self.subTest(output_file=output_file):
                state["tasks"]["feature"]["attempts"][0]["output_file"] = output_file
                errors = []
                result, path, _result_hash = VALIDATOR.selected_root_result(
                    self.root, state, "feature", "feature", errors
                )
                self.assertIsNone(result)
                self.assertIsNone(path)
                self.assertTrue(any("paths are not safely relative" in error for error in errors), errors)

    def test_selected_markdown_and_anchor_hardlinks_fail_closed(self):
        cases = ("normalized", "markdown", "anchor")
        for kind in cases:
            with self.subTest(kind=kind):
                self.build("negative")
                round_state = self.state["reply_rounds"][self.round_id]
                if kind == "normalized":
                    target = self.root / round_state["selected_case_documents"]["amended_claims"]["file_path"]
                elif kind == "markdown":
                    target = self.root / round_state["selected_reply"]["output_file"]
                else:
                    target = self.root / round_state["selected_amendment_review"]["claim_anchor_file"]
                alias = target.with_name(target.name + ".hardlink")
                os.link(target, alias)
                try:
                    errors = self.errors()
                    self.assertTrue(any("unique regular file" in error or "unreadable" in error for error in errors), errors)
                finally:
                    alias.unlink()

    def test_current_claims_origin_must_be_strictly_earlier_round(self):
        origin = {
            "reply_round_id": "oa_04_reply", "task_key": "case-document:oa_04:current_claims",
            "attempt_id": "attempt_001", "result_file": "attempts/origin/result.json",
            "file_path": "attempts/origin/artifacts/normalized.md", "file_sha256": "0" * 64,
        }
        manifest = {"inputs": [{"role": "current_claims", "source_sha256": "0" * 64, "verified_case_document": origin}]}
        state = {"reply_rounds": {
            "oa_03_reply": {"application_number": "CN2024000001A"},
            "oa_04_reply": {"application_number": "CN2024000001A"},
        }}
        errors = []
        VALIDATOR.validate_current_claims_origin(self.root, state, "oa_03_reply", manifest, errors)
        self.assertTrue(any("prior selected reply round" in error for error in errors))

    def test_second_reply_attempt_keeps_first_attempt_markdown_and_hash(self):
        task = self.state["tasks"]["reply:oa_03"]
        first = task["attempts"][0]
        first_path = self.root / first["output_file"]
        first_bytes = first_path.read_bytes()
        first_hash = hashlib.sha256(first_bytes).hexdigest()

        second_dir = self.root / "attempts/reply_oa_03/attempt_002"
        second_path = second_dir / Path(first["output_file"]).name
        second_path.parent.mkdir(parents=True, exist_ok=True)
        second_path.write_bytes(first_bytes + b"\n")
        second_relative = str(second_path.relative_to(self.root))
        delivery_file = VALIDATOR.expected_output(self.round_id, "negative")
        (self.root / delivery_file).write_bytes(second_path.read_bytes())
        second_hash = hashlib.sha256(second_path.read_bytes()).hexdigest()

        task["selected_attempt"] = "attempt_002"
        task["attempts"].append({
            "attempt_id": "attempt_002", "status": "completed",
            "attempt_dir": "attempts/reply_oa_03/attempt_002",
            "output_file": second_relative, "delivery_file": delivery_file,
            "result_sha256": second_hash,
        })
        self.state["reply_rounds"][self.round_id]["selected_reply"] = {
            "task_key": "reply:oa_03", "attempt_id": "attempt_002",
            "output_file": delivery_file, "attempt_output_file": second_relative,
            "result_sha256": second_hash,
        }
        self.rebuild_binding()

        self.assertEqual(first_path.read_bytes(), first_bytes)
        self.assertEqual(hashlib.sha256(first_path.read_bytes()).hexdigest(), first_hash)
        self.assertEqual(self.errors(), [])

    def test_selected_json_and_markdown_results_require_independent_hashes(self):
        self.state["reply_rounds"][self.round_id]["selected_amendment_review"]["result_sha256"] = "0" * 64
        self.assertTrue(any("selected result SHA-256 mismatch" in error for error in self.errors()))
        self.build("negative")
        self.state["reply_rounds"][self.round_id]["selected_reply"]["result_sha256"] = "0" * 64
        self.assertTrue(any("reply" in error and "SHA-256 mismatch" in error for error in self.errors()))

    def test_final_validator_rejects_duplicate_attempt_identity_without_mutating_state(self):
        task = self.state["tasks"]["amendment-review:oa_03"]
        task["attempts"].append(dict(task["attempts"][0]))
        before = json.dumps(self.state, sort_keys=True)
        errors = self.errors()
        self.assertTrue(any("attempt identity is duplicated" in error for error in errors), errors)
        self.assertEqual(json.dumps(self.state, sort_keys=True), before)

    def test_agent_result_payloads_do_not_self_hash(self):
        for relative in (".codex/agents/amendment-review.toml", ".codex/agents/reply-review.toml"):
            text = (ROOT / relative).read_text(encoding="utf-8")
            blocks = [part.split("```", 1)[0] for part in text.split("```json")[1:]]
            self.assertTrue(blocks)
            self.assertTrue(all('"result_sha256"' not in block for block in blocks), relative)

    def test_selected_evidence_is_round_and_literature_bound(self):
        compare_path = self.json_path("compare_D1")
        compare = json.loads(compare_path.read_text(encoding="utf-8"))
        compare["doc_id"] = "D9"
        compare_path.write_text(json.dumps(compare), encoding="utf-8")
        self.assertTrue(any("SHA-256 mismatch" in error for error in self.errors()))
        self.build("negative")
        self.state["tasks"]["compare_D1"]["reply_round_id"] = "oa_02_reply"
        self.assertTrue(any("bound to another reply round" in error for error in self.errors()))
        self.build("negative")
        compare_path = self.json_path("compare_D1")
        compare = json.loads(compare_path.read_text(encoding="utf-8"))
        compare["selected_fulltext_file"] = self.case_document_files["previous_office_action"]
        compare_path.write_text(json.dumps(compare), encoding="utf-8")
        self.save_state()
        errors = self.errors()
        self.assertTrue(any("case_document artifact" in error for error in errors))
        self.assertTrue(any("selected_fulltext_file must use selected fetch artifact" in error for error in errors))

    def test_unselected_current_reply_recheck_tasks_are_skipped_by_both_collectors(self):
        task_specs = (
            ("feature", "reply-feature:oa_03"),
            ("compare", "reply-compare:oa_03:D1"),
            ("judge", "reply-judge:oa_03"),
        )
        for status in ("running", "failed", "interrupted"):
            with self.subTest(status=status):
                state = {"tasks": {}}
                for kind, task_key in task_specs:
                    state["tasks"][task_key] = {
                        "agent": kind,
                        "reply_round_id": self.round_id,
                        "status": status,
                        "selected_attempt": None,
                        "attempts": [],
                    }
                file_errors: list[str] = []
                files = VALIDATOR.selected_evidence_files(
                    self.root, state, file_errors, round_id=self.round_id
                )
                hash_errors: list[str] = []
                hashes = VALIDATOR.selected_evidence_hashes(
                    self.root, state, files, hash_errors, round_id=self.round_id
                )
                self.assertEqual(files, set())
                self.assertEqual(hashes, {})
                self.assertEqual(file_errors, [])
                self.assertEqual(hash_errors, [])

        state = {"tasks": {}}
        for kind, task_key in task_specs:
            state["tasks"][task_key] = {
                "agent": kind,
                "reply_round_id": self.round_id,
                "status": "completed",
                "selected_attempt": None,
                "attempts": [],
            }
        for task_key in ("reply-compare:oa_03:D1", "reply-judge:oa_03"):
            state["tasks"][task_key]["status"] = "completed"
        file_errors = []
        VALIDATOR.selected_evidence_files(self.root, state, file_errors, round_id=self.round_id)
        hash_errors = []
        VALIDATOR.selected_evidence_hashes(
            self.root, state, set(), hash_errors, round_id=self.round_id
        )
        self.assertTrue(file_errors)
        self.assertTrue(hash_errors)

        state["tasks"]["reply-feature:oa_03"] = {
            "agent": "feature", "reply_round_id": self.round_id,
            "status": "failed", "selected_attempt": "attempt_001", "attempts": [],
        }
        file_errors = []
        selected_files = VALIDATOR.selected_evidence_files(
            self.root, state, file_errors, round_id=self.round_id
        )
        hash_errors = []
        VALIDATOR.selected_evidence_hashes(
            self.root, state, selected_files, hash_errors, round_id=self.round_id
        )
        self.assertTrue(file_errors)
        self.assertTrue(hash_errors)

        state["tasks"]["compare_D1"] = {
            "agent": "compare", "status": "failed", "selected_attempt": None, "attempts": [],
        }
        root_errors: list[str] = []
        VALIDATOR.selected_evidence_files(self.root, state, root_errors, round_id=self.round_id)
        VALIDATOR.selected_evidence_hashes(
            self.root, state, set(), root_errors, round_id=self.round_id
        )
        self.assertTrue(any("compare_D1" in error for error in root_errors), root_errors)

    def test_selected_evidence_collectors_reject_output_outside_attempt_dir(self):
        payload_bytes = json.dumps({
            "task_key": "compare_D1",
            "attempt_id": "attempt_001",
            "doc_id": "D1",
        }, sort_keys=True).encode("utf-8")
        valid_output = "attempts/compare_D1/attempt_001/result.json"
        invalid_outputs = (
            "attempts/compare_D1/other/result.json",
            "attempts/compare_D1/attempt_002/result.json",
            "./attempts/compare_D1/attempt_001/result.json",
            "attempts/compare_D1/attempt_001/./result.json",
            "attempts//compare_D1/attempt_001/result.json",
            "attempts/compare_D1/attempt_001/result.json/",
        )
        canonical_outputs = set(invalid_outputs[2:])
        for require_snapshot in (False, True):
            for invalid_output in invalid_outputs:
                with self.subTest(require_snapshot=require_snapshot, output=invalid_output):
                    valid_path = self.root / valid_output
                    valid_path.parent.mkdir(parents=True, exist_ok=True)
                    valid_path.write_bytes(payload_bytes)
                    invalid_path = self.root / invalid_output
                    if invalid_output not in canonical_outputs:
                        invalid_path.parent.mkdir(parents=True, exist_ok=True)
                        invalid_path.write_bytes(payload_bytes)
                    snapshot = VALIDATOR.SECURITY.read_path(valid_path, "selected compare result")
                    bindings, _created = VALIDATOR.SECURITY.materialize(self.root, [snapshot])
                    snapshot_file = str(bindings[valid_path].relative_to(self.root))
                    result_sha256 = hashlib.sha256(payload_bytes).hexdigest()
                    state = {"tasks": {"compare_D1": {
                        "agent": "compare",
                        "reply_round_id": None,
                        "selected_attempt": "attempt_001",
                        "attempts": [{
                            "attempt_id": "attempt_001",
                            "status": "completed",
                            "attempt_dir": "attempts/compare_D1/attempt_001",
                            "output_file": invalid_output,
                            "result_sha256": result_sha256,
                            "result_snapshot_file": snapshot_file,
                        }],
                    }}}

                    file_errors: list[str] = []
                    files = VALIDATOR.selected_evidence_files(
                        self.root,
                        state,
                        file_errors,
                        allowed_doc_ids={"D1"},
                        require_root_snapshots=require_snapshot,
                    )
                    hash_errors: list[str] = []
                    hashes = VALIDATOR.selected_evidence_hashes(
                        self.root, state, {invalid_output}, hash_errors
                    )
                    self.assertEqual(files, set())
                    self.assertEqual(hashes, {})
                    expected_error = "paths are not safely relative" if invalid_output in canonical_outputs else "inside attempt_dir"
                    self.assertTrue(any(expected_error in error for error in file_errors), file_errors)
                    self.assertTrue(any(expected_error in error for error in hash_errors), hash_errors)

    def test_case_document_cannot_be_used_as_selected_prior_art_fulltext(self):
        compare_path = self.json_path("compare_D1")
        compare = json.loads(compare_path.read_text(encoding="utf-8"))
        compare["selected_fulltext_file"] = self.case_document_files["previous_office_action"]
        compare_path.write_text(json.dumps(compare), encoding="utf-8")
        self.assertTrue(any("SHA-256 mismatch" in error for error in self.errors()))

    def test_claim_hashes_cannot_be_validated_from_fragments(self):
        amendment_path = self.json_path("amendment_review")
        fragment = "申请人仅提供修改片段。\n"
        artifact = self.root / self.case_document_files["applicant_statement"]
        artifact.write_text(fragment, encoding="utf-8")
        result_path = self.root / self.case_document_pointers["applicant_statement"]["result_file"]
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result["char_count"] = len(fragment)
        result_path.write_text(json.dumps(result), encoding="utf-8")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review["reply_plan"][0]["evidence_files"] = []
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()
        errors = self.errors()
        self.assertTrue(errors, "fragment should cause validation errors")
        self.assertTrue(any("source_sha256 mismatch" in error or "complete claims" in error for error in errors))

    def test_material_recheck_results_require_selected_attempt_hashes(self):
        _amendment, _task_info, feature_path, _compare, _judge = self.enable_material_recheck()
        feature_path.write_text(feature_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        self.assertTrue(any(
            "selected result SHA-256 mismatch" in error or "original SHA-256 mismatch" in error
            for error in self.errors()
        ))

    def test_selected_compare_digest_and_parse_share_one_snapshot(self):
        amendment_path, task_info_path, _feature_path, compare_path, _judge_path = self.enable_material_recheck()
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        task_info = json.loads(task_info_path.read_text(encoding="utf-8"))
        swapped = json.loads(compare_path.read_text(encoding="utf-8"))
        swapped["doc_id"] = "D9"
        swapped_bytes = json.dumps(swapped).encode("utf-8")
        original_validate_result_hash = VALIDATOR.validate_result_hash
        attack = {"happened": False}

        def hash_then_swap(path, expected, label, errors):
            original_validate_result_hash(path, expected, label, errors)
            if path == compare_path:
                compare_path.write_bytes(swapped_bytes)
                attack["happened"] = True

        errors = []
        with mock.patch.object(VALIDATOR, "validate_result_hash", side_effect=hash_then_swap):
            valid, _evidence = VALIDATOR.validate_evidence_recheck(
                self.root,
                self.state,
                self.round_id,
                self.state["reply_rounds"][self.round_id],
                amendment,
                task_info_path,
                task_info,
                errors,
            )
        self.assertTrue(valid, errors)
        self.assertEqual(errors, [])
        self.assertFalse(attack["happened"], "selected compare was reopened for a second hash/read")

    def test_material_recheck_cannot_expand_beyond_selected_prior_art(self):
        self.enable_material_recheck()
        self.state["reply_rounds"][self.round_id]["selected_evidence_recheck"]["existing_doc_ids"] = ["D9"]
        self.assertTrue(any("cover every selected root-judge" in error for error in self.errors()))

    def test_material_recheck_requires_valid_selected_root_judge(self):
        self.enable_material_recheck()
        self.state["tasks"].pop("judge")
        self.assertTrue(any("selected root judge: task is not registered" in error for error in self.errors()))

        self.enable_material_recheck()
        root_judge_path = self.root / "attempts/judge/attempt_001/result.json"
        root_judge = json.loads(root_judge_path.read_text(encoding="utf-8"))
        root_judge["secondary_prior_art_ids"] = {"D2": True}
        root_judge_path.write_text(json.dumps(root_judge), encoding="utf-8")
        self.save_state()
        self.assertTrue(any("secondary_prior_art_ids must be an array" in error for error in self.errors()))

        self.enable_material_recheck()
        root_judge_path.write_text(root_judge_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        self.assertTrue(any("selected root judge" in error and "SHA-256 mismatch" in error for error in self.errors()))

    def test_missing_case_document_attempt_fails_closed_without_crashing(self):
        self.state["tasks"]["case-document:oa_03:original_description"]["attempts"] = []
        self.assertTrue(any("selected immutable attempt is invalid" in error for error in self.errors()))

    def test_malformed_selected_attempts_fail_closed_without_crashing(self):
        self.state["tasks"]["reply:oa_03"]["attempts"] = None
        errors = self.errors()
        self.assertTrue(any("task attempts must be an array" in error for error in errors))
        self.enable_material_recheck()
        self.state["tasks"]["judge"] = {"agent": "judge", "selected_attempt": "attempt_001", "attempts": None}
        self.assertTrue(any("selected root judge attempts must be an array" in error for error in self.errors()))

    def test_reply_review_requires_nonempty_summary_and_structured_assessment(self):
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["points"][0]["argument_summary"] = " "
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("argument_summary must be non-empty" in error for error in self.errors()))
        self.build("negative")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["reply_plan"][0]["assessment"] = {"kind": "negative_reason", "text": ""}
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("assessment text must be non-empty" in error for error in self.errors()))

    def test_case_document_selection_is_required_after_input_ready(self):
        self.stop_at_amendment("amendment_reviewed")
        self.state["reply_rounds"][self.round_id]["selected_case_documents"].pop("original_description")
        self.assertTrue(any("must select exactly every manifest role" in error for error in self.errors()))
        self.build("negative")
        result_path = self.root / self.case_document_pointers["original_description"]["result_file"]
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result["status"] = "partial"
        result["file_path"] = None
        result["char_count"] = None
        result["error_code"] = "OCR_UNAVAILABLE"
        result["error"] = "redacted"
        result_path.write_text(json.dumps(result), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("selected case document must be successful" in error for error in self.errors()))
        self.build("negative")
        self.state["tasks"]["case-document:oa_03:original_description"]["selected_attempt"] = None
        self.assertTrue(any("pointer must match task selected_attempt" in error for error in self.errors()))

    def test_case_document_source_and_amendment_mapping_cannot_be_swapped(self):
        result_path = self.root / self.case_document_pointers["original_description"]["result_file"]
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result["source_copy_sha256"] = "0" * 64
        result_path.write_text(json.dumps(result), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("source_copy_sha256 must match manifest" in error for error in self.errors()))
        self.build("negative")
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment["case_document_files"]["original_description"] = amendment["case_document_files"]["original_claims"]
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("case_document_files must exactly match" in error for error in self.errors()))

    def test_input_ready_allows_a_partial_case_document_checkpoint(self):
        self.stop_at_amendment("input_ready")
        self.state["reply_rounds"][self.round_id].pop("selected_amendment_review")
        self.state["tasks"].pop("amendment-review:oa_03")
        self.state["reply_rounds"][self.round_id]["selected_case_documents"] = {
            "previous_office_action": self.case_document_pointers["previous_office_action"]
        }
        self.rebuild_binding()
        self.assertEqual(self.errors(), [])

    def test_current_claims_manifest_cannot_self_attest(self):
        errors = []
        VALIDATOR.validate_current_claims_origin(
            self.root, self.state, self.round_id,
            {"inputs": [{"role": "current_claims", "source_sha256": "1" * 64}]}, errors,
        )
        self.assertTrue(any("must record its selected case-document origin" in error for error in errors))

    def test_round_state_requires_a_content_addressed_selected_manifest(self):
        self.state["reply_rounds"][self.round_id]["input_manifest_file"] = "reply_rounds/oa_03_reply/input_manifest.json"
        self.assertTrue(any("content-addressed immutable manifest" in error for error in self.errors()))

    def test_complete_single_and_multiple_claims_must_be_checked(self):
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        for role, text in {
            "applicant_statement": "权利要求1：1. device\n权利要求2：2. sensor\n",
            "amended_claims": "1. device\n2. sensor\n",
        }.items():
            (self.root / self.case_document_files[role]).write_text(text, encoding="utf-8")
            result_path = self.root / self.case_document_pointers[role]["result_file"]
            result = json.loads(result_path.read_text(encoding="utf-8"))
            result["char_count"] = len(text)
            result_path.write_text(json.dumps(result), encoding="utf-8")
        self._rewrite_anchors(amendment)
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()
        self.rebuild_binding()
        self.assertEqual(self.errors(), [])
        amendment["statement_claim_checks"].pop()
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("every complete statement claim" in error for error in self.errors()))

    def test_fragment_is_not_treated_as_complete_claim(self):
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        fragment = "仅有意见片段，未载有完整权利要求。\n"
        (self.root / self.case_document_files["applicant_statement"]).write_text(fragment, encoding="utf-8")
        result_path = self.root / self.case_document_pointers["applicant_statement"]["result_file"]
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result["char_count"] = len(fragment)
        result_path.write_text(json.dumps(result), encoding="utf-8")
        self._rewrite_anchors(amendment)
        amendment["statement_claim_checks"] = []
        amendment["statement_complete_claim_numbers"] = []
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        self.assertEqual(self.errors(), [])

    def test_substantive_difference_and_ambiguous_hypothesis_stop(self):
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment["statement_claim_checks"][0]["comparison"] = "substantive_mismatch"
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("amendment gate must be blocked_input" in error for error in self.errors()))
        amendment["statement_claim_checks"][0]["comparison"] = "match"
        amendment["hypothesis"]["status"] = "ambiguous"
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("amendment gate must be blocked_full_review" in error for error in self.errors()))

    def test_amendment_schema_v2_requires_separate_reasoned_issues(self):
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment.update({
            "schema_version": 2,
            "amendment_changes": [{
                "claim_number": 1,
                "kinds": ["text_only"],
                "summary": "统一标点",
                "basis_locations": ["original_claims: claim 1"],
            }],
        })
        amendment["materiality"]["reasons"] = ["只统一标点，不改变保护范围或既有特征映射。"]
        amendment["article_33"]["reasons"] = ["修改没有引入新的技术信息。"]
        amendment["clarity_support"].update({
            "clarity": {"outcome": "clear", "affected_claim_numbers": [], "reasons": ["保护范围明确。"]},
            "support": {"outcome": "clear", "affected_claim_numbers": [], "reasons": ["完整方案得到说明书支持。"]},
        })
        amendment["hypothesis"]["reason"] = "权威权利要求完整且无需假定。"
        amendment["gate"]["reason"] = "法律审查通过且无实质影响。"
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()
        self.rebuild_binding()
        self.assertEqual(self.errors(), [])

        amendment["clarity_support"]["support"]["reasons"] = []
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()
        self.rebuild_binding()
        self.assertTrue(any("support: reasons must contain non-empty analysis" in error for error in self.errors()))

    def test_original_parts_take_priority_and_conflict_stops(self):
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        self.assertEqual(amendment["claim_source"]["original_basis"], "both_separate_parts_preferred")
        amendment["claim_source"]["conflict"] = True
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("amendment gate must be blocked_input" in error for error in self.errors()))
        amendment["gate"] = {"status": "blocked_input"}
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        self.stop_at_amendment("blocked")
        self.assertEqual(self.errors(), [])

    def enable_material_recheck(self):
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment["materiality"] = {
            "status": "material", "reasons": ["feature changed"], "requires_existing_evidence_recheck": True,
        }
        amendment["gate"] = {"status": "rerun_existing_evidence"}
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        task_info = self.root / "reply_rounds/oa_03_reply/oa_03_task_info.json"
        task_info.write_text(json.dumps({
            "task_id": "CN2024000001A", "publication_number": "CN2024000001A", "patent_title": "Example",
            "claims": self.claims, "abstract": "", "ipc_classifications": [], "applicant_type": "unknown",
            "priority_dates": ["20190101"], "filing_date": "20190101", "publication_date": "20200101",
            "prior_art_cutoff_date": "20190101", "date_boundary_status": "verified",
            "reply_round_id": self.round_id, "notice_round": 3, "application_number": "CN2024000001A",
        }), encoding="utf-8")
        task_info_file = str(task_info.relative_to(self.root))
        task_info_sha = hashlib.sha256(task_info.read_bytes()).hexdigest()
        feature_path = self.root / "attempts/reply_feature_oa_03/attempt_001/result.json"
        feature_path.parent.mkdir(parents=True, exist_ok=True)
        feature_path.write_text(json.dumps({
            "retrieval_contract_version": 2,
            "task_key": "reply-feature:oa_03", "attempt_id": "attempt_001", "task_info_file": task_info_file,
            "task_info_sha256": task_info_sha, "claims_sha256": VALIDATOR.sha256_json(self.claims),
            "atomic_features": claim_features(self.claims),
        }), encoding="utf-8")
        compare_path = self.root / "attempts/reply_compare_oa_03_D1/attempt_001/result.json"
        compare_path.parent.mkdir(parents=True, exist_ok=True)
        fulltext = "attempts/fetch_D1_oa_03/attempt_001/artifacts/fulltext.md"
        compare_path.write_text(json.dumps({
            "task_key": "reply-compare:oa_03:D1", "attempt_id": "attempt_001", "doc_id": "D1",
            "basis_id": "ck-1",
            "task_info_file": task_info_file, "task_info_sha256": task_info_sha,
            "claims_sha256": VALIDATOR.sha256_json(self.claims),
            "feature_result_file": str(feature_path.relative_to(self.root)),
            "feature_result_sha256": hashlib.sha256(feature_path.read_bytes()).hexdigest(),
            "selected_fulltext_file": fulltext,
            "selected_fulltext_sha256": hashlib.sha256((self.root / fulltext).read_bytes()).hexdigest(),
            "feature_matrix": comparison_rows(claim_features(self.claims)),
        }), encoding="utf-8")
        precheck_path = self.root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
        precheck_path.parent.mkdir(parents=True, exist_ok=True)
        precheck_path.write_text(json.dumps({
            "schema_version": 2,
            "phase": "precheck", "task_key": "reply-review-precheck:oa_03", "attempt_id": "attempt_001",
            "reply_round_id": self.round_id, "notice_round": 3, "application_number": "CN2024000001A",
            "input_manifest_file": self.manifest_file, "input_manifest_sha256": self.manifest_sha,
            "input_hashes": self.input_hashes,
            "amendment_review_file": str(amendment_path.relative_to(self.root)),
            "amendment_review_sha256": hashlib.sha256(amendment_path.read_bytes()).hexdigest(),
            "basis_ids": ["ck-1"],
            "points": [{
                "point_id": 1, "basis_id": "ck-1", "challenge_status": "none",
                "used_in_prior_office_action": True, "argument_summary": "申请人主张",
                "claim_basis": "explicit", "argument_merit": "needs_recheck",
                "outcome_impact": "may_change", "chain_coverage": "covered",
            }],
            "route": "rerun_feature_compare_judge", "uses_new_prior_art": False,
            "automatic_search": False,
        }), encoding="utf-8")
        precheck_file = str(precheck_path.relative_to(self.root))
        precheck_sha = hashlib.sha256(precheck_path.read_bytes()).hexdigest()
        judge_path = self.root / "attempts/reply_judge_oa_03/attempt_001/result.json"
        judge_path.parent.mkdir(parents=True, exist_ok=True)
        judge_path.write_text(json.dumps({
            **judge_legal_conclusions(self.claims),
            "task_key": "reply-judge:oa_03", "attempt_id": "attempt_001", "task_info_file": task_info_file,
            "task_info_sha256": task_info_sha, "claims_sha256": VALIDATOR.sha256_json(self.claims),
            "feature_result_file": str(feature_path.relative_to(self.root)),
            "feature_result_sha256": hashlib.sha256(feature_path.read_bytes()).hexdigest(),
            "compare_result_files": [str(compare_path.relative_to(self.root))],
            "compare_result_sha256s": [hashlib.sha256(compare_path.read_bytes()).hexdigest()],
            "precheck_file": precheck_file, "precheck_sha256": precheck_sha, "basis_ids": ["ck-1"],
            "common_knowledge_basis_results": [{
                "basis_id": "ck-1", "used_in_prior_office_action": True,
                "challenge_status": "none", "evidence_status": "presumed_established", "evidence_files": [],
            }],
        }), encoding="utf-8")
        root_judge_path = self.root / "attempts/judge/attempt_001/result.json"
        root_judge_path.parent.mkdir(parents=True, exist_ok=True)
        root_compare_path = self.root / "attempts/compare_D1_oa_03/attempt_001/result.json"
        root_judge_path.write_text(json.dumps({
            **judge_legal_conclusions(self.claims),
            "task_key": "judge", "attempt_id": "attempt_001", "closest_prior_art_id": "D1",
            "compare_result_files": [str(root_compare_path.relative_to(self.root))],
        }), encoding="utf-8")
        self.state["tasks"].update({
            "reply-feature:oa_03": {"agent": "feature", "reply_round_id": self.round_id, "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed", "attempt_dir": "attempts/reply_feature_oa_03/attempt_001", "output_file": str(feature_path.relative_to(self.root)),
            }]},
            "reply-compare:oa_03:D1": {"agent": "compare", "reply_round_id": self.round_id, "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed", "attempt_dir": "attempts/reply_compare_oa_03_D1/attempt_001", "output_file": str(compare_path.relative_to(self.root)),
            }]},
            "reply-judge:oa_03": {"agent": "judge", "reply_round_id": self.round_id, "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed", "attempt_dir": "attempts/reply_judge_oa_03/attempt_001", "output_file": str(judge_path.relative_to(self.root)),
            }]},
            "reply-review-precheck:oa_03": {"agent": "reply-review", "reply_round_id": self.round_id, "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed", "attempt_dir": "attempts/reply_review_precheck_oa_03/attempt_001", "output_file": precheck_file,
            }]},
            "judge": {"agent": "judge", "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed", "attempt_dir": "attempts/judge/attempt_001", "output_file": str(root_judge_path.relative_to(self.root)),
            }]},
        })
        round_state = self.state["reply_rounds"][self.round_id]
        round_state["oa_task_info_file"] = task_info_file
        round_state["oa_task_info_sha256"] = task_info_sha
        round_state["selected_evidence_recheck"] = {
            "existing_doc_ids": ["D1"],
            "feature": {"task_key": "reply-feature:oa_03", "attempt_id": "attempt_001", "result_file": str(feature_path.relative_to(self.root))},
            "compares": [{"task_key": "reply-compare:oa_03:D1", "attempt_id": "attempt_001", "result_file": str(compare_path.relative_to(self.root))}],
            "judge": {"task_key": "reply-judge:oa_03", "attempt_id": "attempt_001", "result_file": str(judge_path.relative_to(self.root))},
        }
        round_state["selected_reply_precheck"] = {
            "task_key": "reply-review-precheck:oa_03", "attempt_id": "attempt_001", "result_file": precheck_file,
        }
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review.update({
            "phase": "final", "route": "rerun_feature_compare_judge", "schema_version": 2,
            "precheck_file": precheck_file, "precheck_sha256": precheck_sha, "basis_ids": ["ck-1"],
            "common_knowledge_basis_results": [{
                "basis_id": "ck-1", "used_in_prior_office_action": True,
                "challenge_status": "none", "evidence_status": "presumed_established", "evidence_files": [],
            }],
        })
        review["points"][0].update({
            "basis_id": "ck-1", "challenge_status": "none", "used_in_prior_office_action": True,
            "claim_basis": "explicit", "argument_merit": "unsupported", "outcome_impact": "none", "chain_coverage": "covered",
        })
        review["reply_plan"][0]["basis_id"] = "ck-1"
        review["common_knowledge"] = {"used_in_prior_office_action": True, "evidence_status": "presumed_established"}
        review["existing_evidence_rechecked"] = True
        review["reply_plan"][0]["evidence_files"] = [str(compare_path.relative_to(self.root))]
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()
        return amendment_path, task_info, feature_path, compare_path, judge_path

    def bind_selected_oa_citations(self):
        """Register a real OA citation table for the rootless recheck case."""
        publication = "CN112527848A"
        round_state = self.state["reply_rounds"][self.round_id]
        pointer = round_state["selected_case_documents"]["previous_office_action"]
        source_path = self.root / pointer["file_path"]
        source_text = "Office action\nD1: CN112527848A\n"
        source_path.write_text(source_text, encoding="utf-8")
        result_path = self.root / pointer["result_file"]
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result["char_count"] = len(source_text)
        result_path.write_text(json.dumps(result), encoding="utf-8")
        pointer["file_sha256"] = hashlib.sha256(source_path.read_bytes()).hexdigest()

        # The citation table resolves OA labels to publication identifiers.
        # Rebind this fixture's one-document recheck to that identifier so
        # selected Fetch/Compare/Judge validation follows the same contract.
        fetch_path = self.json_path("fetch_D1")
        fetch_result = json.loads(fetch_path.read_text(encoding="utf-8"))
        fetch_result["doc_id"] = publication
        fetch_path.write_text(json.dumps(fetch_result), encoding="utf-8")
        root_compare_path = self.json_path("compare_D1")
        root_compare = json.loads(root_compare_path.read_text(encoding="utf-8"))
        root_compare["doc_id"] = publication
        root_compare_path.write_text(json.dumps(root_compare), encoding="utf-8")
        old_recheck_compare_path = self.root / "attempts/reply_compare_oa_03_D1/attempt_001/result.json"
        recheck_compare = json.loads(old_recheck_compare_path.read_text(encoding="utf-8"))
        recheck_compare_path = self.root / "attempts/reply_compare_oa_03_CN112527848A/attempt_001/result.json"
        recheck_compare_path.parent.mkdir(parents=True, exist_ok=True)
        reply_compare_key = f"reply-compare:oa_03:{publication}"
        recheck_compare["task_key"] = reply_compare_key
        recheck_compare["doc_id"] = publication
        recheck_compare_path.write_text(json.dumps(recheck_compare), encoding="utf-8")
        recheck_compare_rel = str(recheck_compare_path.relative_to(self.root))
        recheck_compare_sha = hashlib.sha256(recheck_compare_path.read_bytes()).hexdigest()
        recheck_judge_path = self.root / "attempts/reply_judge_oa_03/attempt_001/result.json"
        recheck_judge = json.loads(recheck_judge_path.read_text(encoding="utf-8"))
        recheck_judge["compare_result_files"] = [recheck_compare_rel]
        recheck_judge["compare_result_sha256s"] = [recheck_compare_sha]
        recheck_judge_path.write_text(json.dumps(recheck_judge), encoding="utf-8")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["reply_plan"][0]["evidence_files"] = [recheck_compare_rel]
        review_path.write_text(json.dumps(review), encoding="utf-8")
        root_judge_path = self.root / "attempts/judge/attempt_001/result.json"
        root_judge = json.loads(root_judge_path.read_text(encoding="utf-8"))
        root_judge["closest_prior_art_id"] = publication
        root_judge_path.write_text(json.dumps(root_judge), encoding="utf-8")
        self.state["documents"][publication] = self.state["documents"].pop("D1")
        judge_pointer = round_state["selected_evidence_recheck"]["judge"]
        reply_judge_path = self.root / judge_pointer["result_file"]
        reply_judge = json.loads(reply_judge_path.read_text(encoding="utf-8"))
        for row in reply_judge["claim_results"]:
            row["compare_doc_ids"] = [publication]
        reply_judge_path.write_text(json.dumps(reply_judge), encoding="utf-8")
        recheck_task = self.state["tasks"].pop("reply-compare:oa_03:D1")
        self.state["tasks"][reply_compare_key] = recheck_task
        recheck_task["attempts"][0]["attempt_dir"] = str(recheck_compare_path.parent.relative_to(self.root))
        recheck_task["attempts"][0]["output_file"] = str(recheck_compare_path.relative_to(self.root))
        recheck = round_state["selected_evidence_recheck"]
        recheck["existing_doc_ids"] = [publication]
        recheck["compares"][0]["task_key"] = reply_compare_key
        recheck["compares"][0]["result_file"] = recheck_compare_rel

        # Citation registration is an input-stage transaction.  Restore the
        # completed checkpoint in memory after the transaction so the fixture
        # can validate the already-built material recheck.
        self.state["revision"] = 0
        round_state["status"] = "input_ready"
        self.save_state()
        VALIDATOR.REPLY_EVIDENCE.register_citations(
            self.root, notice_round=3, expected_revision=0
        )
        self.state = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))
        self.state["reply_rounds"][self.round_id]["status"] = "completed"
        selected_round = self.state["reply_rounds"][self.round_id]
        reply_judge.update({field: selected_round[field] for field in ("oa_citations_file", "oa_citations_sha256")})
        reply_judge_path.write_text(json.dumps(reply_judge), encoding="utf-8")
        compare_pointer = self.state["reply_rounds"][self.round_id]["selected_evidence_recheck"]["compares"][0]
        self.state["tasks"][reply_compare_key]["attempts"][0]["result_snapshot_file"] = compare_pointer["result_snapshot_file"]
        self.save_state()

    def refresh_reply_precheck_binding(self):
        precheck_path = self.root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
        precheck = json.loads(precheck_path.read_text(encoding="utf-8"))
        precheck_file = str(precheck_path.relative_to(self.root))
        precheck_sha = hashlib.sha256(precheck_path.read_bytes()).hexdigest()
        pointer = self.state["reply_rounds"][self.round_id].get("selected_reply_precheck")
        if isinstance(pointer, dict):
            pointer["result_sha256"] = precheck_sha
        judge_pointer = self.state["reply_rounds"][self.round_id].get("selected_evidence_recheck", {}).get("judge", {})
        judge_path = self.root / judge_pointer.get("result_file", "")
        if judge_path.is_file():
            judge = json.loads(judge_path.read_text(encoding="utf-8"))
            judge.update({
                "precheck_file": precheck_file, "precheck_sha256": precheck_sha,
                "basis_ids": precheck.get("basis_ids"),
            })
            judge_path.write_text(json.dumps(judge), encoding="utf-8")
        review_pointer = self.state["reply_rounds"][self.round_id].get("selected_reply_review")
        review_path = self.root / review_pointer.get("result_file", "") if isinstance(review_pointer, dict) else None
        if review_path is not None and review_path.is_file():
            review = json.loads(review_path.read_text(encoding="utf-8"))
            review.update({
                "precheck_file": precheck_file, "precheck_sha256": precheck_sha,
                "basis_ids": precheck.get("basis_ids"),
            })
            review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()
        return precheck_path, precheck, precheck_sha

    def test_reply_precheck_registers_stable_basis_ids_and_rejects_bad_sets(self):
        for label in ("missing", "duplicate", "extra", "unmatched", "not_corresponding"):
            with self.subTest(case=label):
                self.build("negative")
                self.enable_material_recheck()
                precheck_path = self.root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
                precheck = json.loads(precheck_path.read_text(encoding="utf-8"))
                if label == "missing":
                    precheck["points"][0].pop("basis_id")
                elif label == "duplicate":
                    precheck["basis_ids"] = ["ck-1", "ck-1"]
                elif label == "extra":
                    precheck["basis_ids"] = ["ck-1", "ck-2"]
                else:
                    if label == "unmatched":
                        precheck["points"][0]["used_in_prior_office_action"] = False
                        precheck["route"] = "rerun_feature_compare_judge"
                precheck_path.write_text(json.dumps(precheck), encoding="utf-8")
                self.refresh_reply_precheck_binding()
                if label == "not_corresponding":
                    judge_pointer = self.state["reply_rounds"][self.round_id]["selected_evidence_recheck"]["judge"]
                    judge_path = self.root / judge_pointer["result_file"]
                    judge = json.loads(judge_path.read_text(encoding="utf-8"))
                    judge["common_knowledge_basis_results"][0]["basis_id"] = "not-in-precheck"
                    judge_path.write_text(json.dumps(judge), encoding="utf-8")
                    self.save_state()
                errors = self.errors()
                self.assertTrue(any("basis" in error or "full review" in error for error in errors), errors)
                if label == "unmatched":
                    self.assertTrue(any("cannot be presumed" in error for error in errors), errors)

    def test_reply_precheck_path_hash_schema_and_missing_input_fail_closed(self):
        cases = ("missing", "old_schema", "path", "hash")
        for label in cases:
            with self.subTest(case=label):
                self.build("negative")
                self.enable_material_recheck()
                round_state = self.state["reply_rounds"][self.round_id]
                if label == "missing":
                    round_state.pop("selected_reply_precheck")
                elif label == "old_schema":
                    precheck_path = self.root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
                    precheck = json.loads(precheck_path.read_text(encoding="utf-8"))
                    precheck["schema_version"] = 1
                    precheck_path.write_text(json.dumps(precheck), encoding="utf-8")
                    self.refresh_reply_precheck_binding()
                else:
                    review_path = self.json_path("reply_review")
                    review = json.loads(review_path.read_text(encoding="utf-8"))
                    review["precheck_file" if label == "path" else "precheck_sha256"] = (
                        "attempts/other/result.json" if label == "path" else "0" * 64
                    )
                    review_path.write_text(json.dumps(review), encoding="utf-8")
                self.save_state()
                errors = self.errors()
                self.assertTrue(any("precheck" in error or "schema" in error for error in errors), errors)

    def test_reply_judge_challenge_statuses_without_evidence_do_not_establish(self):
        for challenge_status in ("denied", "evidence_requested", "denied_and_evidence_requested"):
            with self.subTest(challenge_status=challenge_status):
                self.build("negative")
                self.enable_material_recheck()
                precheck_path = self.root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
                precheck = json.loads(precheck_path.read_text(encoding="utf-8"))
                precheck["points"][0]["challenge_status"] = challenge_status
                precheck_path.write_text(json.dumps(precheck), encoding="utf-8")
                _path, _precheck, precheck_sha = self.refresh_reply_precheck_binding()
                judge_pointer = self.state["reply_rounds"][self.round_id]["selected_evidence_recheck"]["judge"]
                judge_path = self.root / judge_pointer["result_file"]
                judge = json.loads(judge_path.read_text(encoding="utf-8"))
                judge["common_knowledge_basis_results"] = [{
                    "basis_id": "ck-1", "used_in_prior_office_action": True,
                    "challenge_status": challenge_status, "evidence_status": "sufficient", "evidence_files": [],
                }]
                judge["precheck_sha256"] = precheck_sha
                judge_path.write_text(json.dumps(judge), encoding="utf-8")
                review_path = self.json_path("reply_review")
                review = json.loads(review_path.read_text(encoding="utf-8"))
                review["common_knowledge_basis_results"] = judge["common_knowledge_basis_results"]
                review["common_knowledge"] = {"used_in_prior_office_action": True, "evidence_status": "sufficient"}
                review["points"][0]["challenge_status"] = challenge_status
                review["precheck_sha256"] = precheck_sha
                review_path.write_text(json.dumps(review), encoding="utf-8")
                self.save_state()
                self.assertTrue(any("sufficient without evidence" in error for error in self.errors()), self.errors())

    def test_mixed_reply_judge_basis_statuses_stay_isolated(self):
        self.enable_material_recheck()
        precheck_path = self.root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
        precheck = json.loads(precheck_path.read_text(encoding="utf-8"))
        second = dict(precheck["points"][0])
        second.update({
            "point_id": 2, "basis_id": "ck-2", "challenge_status": "denied",
            "argument_summary": "第二项申请人主张", "argument_merit": "needs_recheck", "outcome_impact": "may_change",
        })
        precheck["basis_ids"] = ["ck-1", "ck-2"]
        precheck["points"] = [precheck["points"][0], second]
        precheck_path.write_text(json.dumps(precheck), encoding="utf-8")
        _path, _precheck, precheck_sha = self.refresh_reply_precheck_binding()
        judge_pointer = self.state["reply_rounds"][self.round_id]["selected_evidence_recheck"]["judge"]
        judge_path = self.root / judge_pointer["result_file"]
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        basis_results = [
            {
                "basis_id": "ck-1", "used_in_prior_office_action": True,
                "challenge_status": "none", "evidence_status": "presumed_established", "evidence_files": [],
            },
            {
                "basis_id": "ck-2", "used_in_prior_office_action": True,
                "challenge_status": "denied", "evidence_status": "needs_review", "evidence_files": [],
            },
        ]
        judge.update({"precheck_sha256": precheck_sha, "basis_ids": ["ck-1", "ck-2"], "common_knowledge_basis_results": basis_results})
        judge_path.write_text(json.dumps(judge), encoding="utf-8")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review.update({
            "outcome": "mixed", "basis_ids": ["ck-1", "ck-2"], "precheck_sha256": precheck_sha,
            "common_knowledge": {"used_in_prior_office_action": True, "evidence_status": "per_basis"},
            "common_knowledge_basis_results": basis_results,
        })
        review["points"][0]["challenge_status"] = "none"
        review["points"].append(second)
        review["reply_plan"][0]["basis_id"] = "ck-1"
        review["reply_plan"][0]["disposition"] = "negative"
        review["reply_plan"].append({
            "point_id": 2, "basis_id": "ck-2", "disposition": "review_note",
            "assessment": {"kind": "review_reason", "text": "第二项需要逐项复核。"}, "evidence_files": [],
        })
        review_path.write_text(json.dumps(review), encoding="utf-8")
        round_state = self.state["reply_rounds"][self.round_id]
        round_state.pop("selected_reply", None)
        self.state["tasks"].pop("reply:oa_03", None)
        for outcome in VALIDATOR.OUTPUT_NAMES:
            (self.root / VALIDATOR.expected_output(self.round_id, outcome)).unlink(missing_ok=True)
        round_state["status"] = "reply_reviewed"
        self.save_state()
        self.assertEqual(self.errors(), [])

        basis_results[1]["evidence_status"] = "sufficient"
        judge["common_knowledge_basis_results"] = basis_results
        judge_path.write_text(json.dumps(judge), encoding="utf-8")
        review["common_knowledge_basis_results"] = basis_results
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()
        self.assertTrue(any("sufficient without evidence" in error for error in self.errors()), self.errors())

        cross_basis_evidence = self.state["reply_rounds"][self.round_id]["selected_evidence_recheck"]["compares"][0]["result_file"]
        basis_results[1]["evidence_files"] = [cross_basis_evidence]
        judge["common_knowledge_basis_results"] = basis_results
        judge_path.write_text(json.dumps(judge), encoding="utf-8")
        review["common_knowledge_basis_results"] = basis_results
        review["reply_plan"][1]["evidence_files"] = [cross_basis_evidence]
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()
        self.assertTrue(any("belongs to another basis" in error for error in self.errors()), self.errors())

    def test_explicit_multi_basis_snapshot_owner_supports_only_declared_basis(self):
        self.enable_material_recheck()
        compare_path = self.root / "attempts/reply_compare_oa_03_D1/attempt_001/result.json"
        compare = json.loads(compare_path.read_text(encoding="utf-8"))
        compare.pop("basis_id", None)
        compare["basis_ids"] = ["ck-1", "ck-2"]
        compare_path.write_text(json.dumps(compare), encoding="utf-8")

        precheck_path = self.root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
        precheck = json.loads(precheck_path.read_text(encoding="utf-8"))
        precheck["points"][0]["challenge_status"] = "denied"
        second = dict(precheck["points"][0])
        second.update({"point_id": 2, "basis_id": "ck-2", "argument_summary": "第二项主张"})
        precheck["basis_ids"] = ["ck-1", "ck-2"]
        precheck["points"].append(second)
        precheck_path.write_text(json.dumps(precheck), encoding="utf-8")
        _path, _precheck, precheck_sha = self.refresh_reply_precheck_binding()

        compare_relative = str(compare_path.relative_to(self.root))
        compare_hash = hashlib.sha256(compare_path.read_bytes()).hexdigest()
        judge_pointer = self.state["reply_rounds"][self.round_id]["selected_evidence_recheck"]["judge"]
        judge_path = self.root / judge_pointer["result_file"]
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        basis_results = [
            {
                "basis_id": basis_id,
                "used_in_prior_office_action": True,
                "challenge_status": "denied",
                "evidence_status": "needs_review",
                "evidence_files": [compare_relative],
            }
            for basis_id in ("ck-1", "ck-2")
        ]
        judge.update({
            "precheck_sha256": precheck_sha,
            "basis_ids": ["ck-1", "ck-2"],
            "compare_result_sha256s": [compare_hash],
            "common_knowledge_basis_results": basis_results,
        })
        judge_path.write_text(json.dumps(judge), encoding="utf-8")

        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review.update({
            "outcome": "mixed",
            "basis_ids": ["ck-1", "ck-2"],
            "precheck_sha256": precheck_sha,
            "common_knowledge": {"used_in_prior_office_action": True, "evidence_status": "needs_review"},
            "common_knowledge_basis_results": basis_results,
            "existing_evidence_rechecked": True,
        })
        review["points"][0].update({"basis_id": "ck-1", "challenge_status": "denied"})
        review["points"].append(dict(second))
        review["reply_plan"][0].update({
            "basis_id": "ck-1",
            "disposition": "review_note",
            "assessment": {"kind": "review_reason", "text": "第一项逐项复核。"},
            "evidence_files": [compare_relative],
        })
        review["reply_plan"].append({
            "point_id": 2,
            "basis_id": "ck-2",
            "disposition": "review_note",
            "assessment": {"kind": "review_reason", "text": "第二项逐项复核。"},
            "evidence_files": [compare_relative],
        })
        review_path.write_text(json.dumps(review), encoding="utf-8")
        round_state = self.state["reply_rounds"][self.round_id]
        round_state.pop("selected_reply", None)
        round_state["status"] = "reply_reviewed"
        self.state["tasks"].pop("reply:oa_03", None)
        for outcome in VALIDATOR.OUTPUT_NAMES:
            (self.root / VALIDATOR.expected_output(self.round_id, outcome)).unlink(missing_ok=True)
        self.save_state()
        self.assertEqual(self.errors(), [])

        compare.pop("basis_ids")
        compare_path.write_text(json.dumps(compare), encoding="utf-8")
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        judge["compare_result_sha256s"] = [hashlib.sha256(compare_path.read_bytes()).hexdigest()]
        judge_path.write_text(json.dumps(judge), encoding="utf-8")
        self.save_state()
        self.assertTrue(any("belongs to another basis" in error for error in self.errors()), self.errors())

        compare["basis_ids"] = ["ck-2"]
        compare_path.write_text(json.dumps(compare), encoding="utf-8")
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        judge["compare_result_sha256s"] = [hashlib.sha256(compare_path.read_bytes()).hexdigest()]
        judge_path.write_text(json.dumps(judge), encoding="utf-8")
        self.save_state()
        self.assertTrue(any("belongs to another basis" in error for error in self.errors()), self.errors())

    def test_evidence_owner_declarations_reject_extra_duplicate_reverse_and_nonstring_ids(self):
        cases = {
            "extra": {"basis_ids": ["ck-1", "ck-3"]},
            "duplicate": {"basis_ids": ["ck-1", "ck-1"]},
            "reverse": {"basis_ids": ["ck-2", "ck-1"]},
            "nonstring": {"basis_ids": ["ck-1", 2]},
        }
        for label, payload in cases.items():
            with self.subTest(case=label):
                errors = []
                owners, explicit = VALIDATOR._evidence_basis_owners(
                    payload,
                    "attempts/compare_D1_oa_03/attempt_001/result.json",
                    ["ck-1", "ck-2"],
                    errors,
                    trusted=True,
                    selected_paths={"attempts/compare_D1_oa_03/attempt_001/result.json"},
                )
                self.assertEqual(owners, set())
                self.assertTrue(explicit)
                self.assertTrue(errors)

    def test_reply_judge_evidence_registry_rejects_arbitrary_and_changed_files(self):
        for case in ("arbitrary", "hash_changed"):
            with self.subTest(case=case):
                self.build("negative")
                self.enable_material_recheck()
                judge_pointer = self.state["reply_rounds"][self.round_id]["selected_evidence_recheck"]["judge"]
                judge_path = self.root / judge_pointer["result_file"]
                if case == "arbitrary":
                    judge = json.loads(judge_path.read_text(encoding="utf-8"))
                    judge["common_knowledge_basis_results"][0].update({
                        "evidence_status": "sufficient",
                        "evidence_files": ["attempts/not-selected/not-a-real-evidence.json"],
                    })
                    judge_path.write_text(json.dumps(judge), encoding="utf-8")
                    self.save_state()
                else:
                    compare_path = self.root / self.state["reply_rounds"][self.round_id]["selected_evidence_recheck"]["compares"][0]["result_file"]
                    compare_path.write_text(
                        compare_path.read_text(encoding="utf-8") + "\nchanged\n",
                        encoding="utf-8",
                    )
                errors = self.errors()
                self.assertTrue(errors, case)
                if case == "arbitrary":
                    self.assertTrue(any("evidence_files are not selected evidence" in error for error in errors), errors)
                else:
                    self.assertTrue(any("SHA-256 mismatch" in error for error in errors), errors)

    def test_material_amendment_requires_existing_evidence_recheck(self):
        self.enable_material_recheck()
        self.assertEqual(self.errors(), [])

    def test_full_recheck_rejects_missing_duplicate_and_extra_feature_ids(self):
        cases = {
            "missing": [{"feature_id": "F1", "match_status": "missing"}],
            "duplicate": [
                {"feature_id": "F1", "match_status": "missing"},
                {"feature_id": "F1", "match_status": "full"},
                {"feature_id": "F2", "match_status": "missing"},
            ],
            "extra": [
                {"feature_id": "F1", "match_status": "missing"},
                {"feature_id": "F2", "match_status": "missing"},
                {"feature_id": "F3", "match_status": "missing"},
            ],
        }
        for label, matrix in cases.items():
            with self.subTest(case=label):
                self.build("negative")
                _amendment, _task_info, feature_path, compare_path, _judge = self.enable_material_recheck()
                feature = json.loads(feature_path.read_text(encoding="utf-8"))
                feature["atomic_features"] = [
                    {"id": "F1", "translation_variants_en": ["device", "apparatus"]},
                    {"id": "F2", "translation_variants_en": ["sensor", "detector"]},
                ]
                feature_path.write_text(json.dumps(feature), encoding="utf-8")
                compare = json.loads(compare_path.read_text(encoding="utf-8"))
                compare["feature_result_sha256"] = hashlib.sha256(feature_path.read_bytes()).hexdigest()
                compare["feature_matrix"] = matrix
                compare_path.write_text(json.dumps(compare), encoding="utf-8")
                self.save_state()
                errors = self.errors()
                self.assertTrue(any("feature_matrix" in error for error in errors), errors)

    def test_judge_only_recheck_reuses_root_feature_compare_for_recomposition_or_argument(self):
        amendment_path, _task_info, _reply_feature, _reply_compare, judge_path = self.enable_material_recheck()
        root_feature = self.root / "attempts/feature/attempt_001/result.json"
        root_feature.parent.mkdir(parents=True, exist_ok=True)
        root_feature.write_text(json.dumps({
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
                "output_file": str(root_feature.relative_to(self.root)),
            }],
        }
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment.update({
            "schema_version": 3,
            "amendment_changes": [{
                "claim_number": 1, "kinds": ["add"],
                "summary": "合并既有从属限定", "basis_locations": ["original_claims: claim 1"],
            }],
            "claim_change_type": "exact_recomposition",
            "claim_projection": [{
                "new_claim_number": 1,
                "source_claim_numbers": [1, 2],
                "reused_feature_ids": ["F1", "F2"],
                "new_or_changed_feature_exists": False,
                "relationship_changed": False,
            }],
            "feature_reusable": True,
            "compare_reusable": True,
            "judge_recheck_required": True,
        })
        amendment["article_33"]["reasons"] = ["修改未引入原申请以外的技术信息。"]
        amendment["clarity_support"].update({
            "clarity": {"outcome": "clear", "affected_claim_numbers": [], "reasons": ["保护范围明确。"]},
            "support": {"outcome": "clear", "affected_claim_numbers": [], "reasons": ["完整方案得到支持。"]},
        })
        amendment["hypothesis"]["reason"] = "权威文本完整，无需假定。"
        amendment["gate"]["reason"] = "精确重组需要重新评价整体组合。"
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        precheck_path = self.root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
        precheck = json.loads(precheck_path.read_text(encoding="utf-8"))
        precheck["route"] = "reuse_feature_compare_rerun_judge"
        precheck["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        precheck_path.write_text(json.dumps(precheck), encoding="utf-8")
        precheck_file = str(precheck_path.relative_to(self.root))
        precheck_sha = hashlib.sha256(precheck_path.read_bytes()).hexdigest()
        root_compare = self.json_path("compare_D1")
        root_compare_result = json.loads(root_compare.read_text(encoding="utf-8"))
        root_compare_result["feature_matrix"] = [
            {"feature_id": "F1", "match_status": "full"},
            {"feature_id": "F2", "match_status": "full"},
        ]
        root_compare.write_text(json.dumps(root_compare_result), encoding="utf-8")
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        judge.update({
            "feature_result_file": str(root_feature.relative_to(self.root)),
            "feature_result_sha256": hashlib.sha256(root_feature.read_bytes()).hexdigest(),
            "compare_result_files": [str(root_compare.relative_to(self.root))],
            "compare_result_sha256s": [hashlib.sha256(root_compare.read_bytes()).hexdigest()],
            "claim_projection": amendment["claim_projection"],
            "precheck_file": precheck_file, "precheck_sha256": precheck_sha, "basis_ids": ["ck-1"],
            "common_knowledge_basis_results": [{
                "basis_id": "ck-1", "used_in_prior_office_action": True,
                "challenge_status": "none", "evidence_status": "presumed_established", "evidence_files": [],
            }],
        })
        judge_path.write_text(json.dumps(judge), encoding="utf-8")
        round_state = self.state["reply_rounds"][self.round_id]
        round_state["selected_evidence_recheck"] = {
            "mode": "judge_only",
            "existing_doc_ids": ["D1"],
            "judge": {
                "task_key": "reply-judge:oa_03", "attempt_id": "attempt_001",
                "result_file": str(judge_path.relative_to(self.root)),
            },
        }
        self.state["tasks"].pop("reply-feature:oa_03")
        self.state["tasks"].pop("reply-compare:oa_03:D1")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review["route"] = "reuse_feature_compare_rerun_judge"
        review["precheck_file"] = precheck_file
        review["precheck_sha256"] = precheck_sha
        review["reply_plan"][0]["evidence_files"] = [str(root_compare.relative_to(self.root))]
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()

        self.assertEqual(self.errors(), [])

        amendment["claim_change_type"] = "unchanged"
        amendment["claim_projection"] = []
        amendment["judge_recheck_required"] = False
        amendment["materiality"] = {
            "status": "not_material", "reasons": ["仅文字调整。"],
            "requires_existing_evidence_recheck": False,
        }
        amendment["amendment_changes"] = [{
            "claim_number": 1, "kinds": ["text_only"],
            "summary": "仅文字调整", "basis_locations": ["original_claims: claim 1"],
        }]
        amendment["gate"] = {"status": "proceed", "reason": "修改本身不要求重审。"}
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        judge["claim_projection"] = []
        judge_path.write_text(json.dumps(judge), encoding="utf-8")
        precheck_path = self.root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
        precheck_path.parent.mkdir(parents=True, exist_ok=True)
        precheck = {
            "schema_version": 2,
            "phase": "precheck", "task_key": "reply-review-precheck:oa_03",
            "attempt_id": "attempt_001", "reply_round_id": self.round_id,
            "notice_round": 3, "application_number": "CN2024000001A",
            "input_manifest_file": self.manifest_file,
            "input_manifest_sha256": self.manifest_sha,
            "input_hashes": self.input_hashes,
            "amendment_review_file": str(amendment_path.relative_to(self.root)),
            "amendment_review_sha256": hashlib.sha256(amendment_path.read_bytes()).hexdigest(),
            "basis_ids": ["ck-1"],
            "points": [{
                "point_id": 1, "basis_id": "ck-1", "challenge_status": "none",
                "used_in_prior_office_action": True, "argument_summary": "申请人主张",
                "claim_basis": "explicit", "argument_merit": "needs_recheck",
                "outcome_impact": "may_change", "chain_coverage": "covered",
            }],
            "route": "reuse_feature_compare_rerun_judge",
            "uses_new_prior_art": False, "automatic_search": False,
        }
        precheck_path.write_text(json.dumps(precheck), encoding="utf-8")
        precheck_file = str(precheck_path.relative_to(self.root))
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
        self.state["tasks"]["reply-review-precheck:oa_03"] = {
            "agent": "reply-review", "reply_round_id": self.round_id,
            "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": "attempts/reply_review_precheck_oa_03/attempt_001",
                "output_file": str(precheck_path.relative_to(self.root)),
            }],
        }
        round_state["selected_reply_precheck"] = {
            "task_key": "reply-review-precheck:oa_03", "attempt_id": "attempt_001",
            "result_file": str(precheck_path.relative_to(self.root)),
        }
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review.update({
            "phase": "final", "route": "reuse_feature_compare_rerun_judge", "schema_version": 2,
            "precheck_file": precheck_file, "precheck_sha256": precheck_sha, "basis_ids": ["ck-1"],
            "common_knowledge_basis_results": [{
                "basis_id": "ck-1", "used_in_prior_office_action": True,
                "challenge_status": "none", "evidence_status": "presumed_established", "evidence_files": [],
            }],
        })
        review["points"][0].update({
            "basis_id": "ck-1", "challenge_status": "none", "used_in_prior_office_action": True,
            "claim_basis": "explicit", "argument_merit": "unsupported",
            "outcome_impact": "none", "chain_coverage": "covered",
        })
        review["reply_plan"][0]["basis_id"] = "ck-1"
        review["common_knowledge"] = {"used_in_prior_office_action": True, "evidence_status": "presumed_established"}
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()

        self.assertEqual(self.errors(), [])

        review.pop("phase")
        review.pop("route")
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()
        self.assertTrue(any("phase must be final" in error for error in self.errors()))

    def test_material_recheck_accepts_npl_doc_id_and_safe_round_paths(self):
        _amendment, task_info, feature_path, d1_compare_path, judge_path = self.enable_material_recheck()
        d2_doc_id = "NPL:arXiv:2211.04337"
        d2_fulltext = self.root / "attempts/fetch_NPL_arXiv_2211_04337/attempt_001/artifacts/fulltext.md"
        d2_fulltext.parent.mkdir(parents=True, exist_ok=True)
        d2_fulltext.write_text("selected arXiv fulltext", encoding="utf-8")
        d2_fetch_result = d2_fulltext.parents[1] / "result.json"
        d2_fetch_result.write_text(json.dumps({
            "task_key": "fetch_NPL_arXiv:2211.04337", "attempt_id": "attempt_001",
            "task_id": "CN2024000001A", "mode": "external_document", "status": "success",
            "method": "exact_url_pdf_ocr", "require_ocr": True,
            "file_path": str(d2_fulltext.relative_to(self.root)),
            "char_count": len("selected arXiv fulltext"),
            "attempts": [
                {"source": "exact_arxiv_url", "status": "success"},
                {
                    "source": "paddleocr_vl", "status": "success",
                    "source_relative": "attempts/fetch_NPL_arXiv_2211_04337/attempt_001/artifacts/source.pdf",
                    "source_sha256": "1" * 64,
                    "staged_path": "/configured/ocr-staging/input.pdf", "staged_sha256": "1" * 64,
                    "staged_candidate_path": "/configured/ocr-staging/candidate.md",
                    "candidate_sha256": "2" * 64, "staging_cleaned": True,
                },
            ],
            "error_code": None, "error": None, "external_doc_id": "arXiv:2211.04337",
            "source_type": "arxiv", "source_path": "https://arxiv.org/abs/2211.04337",
        }), encoding="utf-8")
        d2_compare = self.root / "attempts/reply_compare_oa_03_NPL_arXiv_2211_04337/attempt_001/result.json"
        d2_compare.parent.mkdir(parents=True, exist_ok=True)
        d2_compare.write_text(json.dumps({
            "task_key": "reply-compare:oa_03:NPL:arXiv:2211.04337", "attempt_id": "attempt_001",
            "doc_id": d2_doc_id, "task_info_file": str(task_info.relative_to(self.root)),
            "task_info_sha256": hashlib.sha256(task_info.read_bytes()).hexdigest(),
            "claims_sha256": VALIDATOR.sha256_json(self.claims),
            "feature_result_file": str(feature_path.relative_to(self.root)),
            "feature_result_sha256": hashlib.sha256(feature_path.read_bytes()).hexdigest(),
            "selected_fulltext_file": str(d2_fulltext.relative_to(self.root)),
            "selected_fulltext_sha256": hashlib.sha256(d2_fulltext.read_bytes()).hexdigest(),
            "feature_matrix": comparison_rows(claim_features(self.claims)),
        }), encoding="utf-8")
        base_compare = self.root / f"attempts/compare_{VALIDATOR.recheck_task_key_fs(d2_doc_id)}/attempt_001/result.json"
        base_compare.parent.mkdir(parents=True, exist_ok=True)
        base_compare.write_text(json.dumps({
            "task_key": f"compare_{d2_doc_id}", "attempt_id": "attempt_001", "doc_id": d2_doc_id,
            "selected_fulltext_file": str(d2_fulltext.relative_to(self.root)),
            "selected_fulltext_sha256": hashlib.sha256(d2_fulltext.read_bytes()).hexdigest(),
        }), encoding="utf-8")
        self.state["tasks"]["fetch_NPL_arXiv:2211.04337"] = {
            "agent": "fetch", "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": str(d2_fetch_result.parent.relative_to(self.root)),
                "output_file": str(d2_fetch_result.relative_to(self.root)),
                "require_ocr": True,
            }],
        }
        self.state["tasks"][f"reply-compare:oa_03:{d2_doc_id}"] = {
            "agent": "compare", "reply_round_id": self.round_id, "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": str(d2_compare.parent.relative_to(self.root)),
                "output_file": str(d2_compare.relative_to(self.root)),
            }],
        }
        self.state["tasks"][f"compare_{d2_doc_id}"] = {
            "agent": "compare", "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": str(base_compare.parent.relative_to(self.root)),
                "output_file": str(base_compare.relative_to(self.root)),
            }],
        }
        self.state["documents"][d2_doc_id] = {
            "selected_f_attempt": "attempt_001",
            "f_attempts": [{
                "attempt_id": "attempt_001",
                "fulltext_file": str(d2_fulltext.relative_to(self.root)),
                "result_file": str(d2_fetch_result.relative_to(self.root)),
            }],
        }
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        judge["compare_result_files"].append(str(d2_compare.relative_to(self.root)))
        judge["compare_result_sha256s"].append(hashlib.sha256(d2_compare.read_bytes()).hexdigest())
        judge_path.write_text(json.dumps(judge), encoding="utf-8")
        root_judge_path = self.root / "attempts/judge/attempt_001/result.json"
        root_judge = json.loads(root_judge_path.read_text(encoding="utf-8"))
        root_judge["secondary_prior_art_ids"] = [d2_doc_id]
        root_judge["compare_result_files"] = [
            "attempts/compare_D1_oa_03/attempt_001/result.json",
            str(base_compare.relative_to(self.root)),
        ]
        root_judge_path.write_text(json.dumps(root_judge), encoding="utf-8")
        self.state["reply_rounds"][self.round_id]["selected_evidence_recheck"] = {
            "existing_doc_ids": ["D1", d2_doc_id],
            "feature": {"task_key": "reply-feature:oa_03", "attempt_id": "attempt_001", "result_file": str(feature_path.relative_to(self.root))},
            "compares": [
                {"task_key": "reply-compare:oa_03:D1", "attempt_id": "attempt_001", "result_file": str(d1_compare_path.relative_to(self.root))},
                {"task_key": f"reply-compare:oa_03:{d2_doc_id}", "attempt_id": "attempt_001", "result_file": str(d2_compare.relative_to(self.root))},
            ],
            "judge": {"task_key": "reply-judge:oa_03", "attempt_id": "attempt_001", "result_file": str(judge_path.relative_to(self.root))},
        }
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["prior_art_fulltext_files"].append(str(d2_fulltext.relative_to(self.root)))
        review["reply_plan"][0]["evidence_files"].append(str(d2_compare.relative_to(self.root)))
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()

        self.assertEqual(VALIDATOR.recheck_task_key_fs(d2_doc_id), "NPL_arXiv_2211_04337")
        self.assertNotEqual(
            VALIDATOR.recheck_task_key_fs("NPL:a_b"),
            VALIDATOR.recheck_task_key_fs("NPL:a.b"),
        )
        self.assertNotIn(":", str(d2_compare.parent.relative_to(self.root)))
        self.assertEqual(self.errors(), [])
        binding_errors = []
        VALIDATOR.validate_reply_task_bindings(self.root, self.state, self.state["reply_rounds"], binding_errors)
        self.assertEqual(binding_errors, [])

    def test_recheck_task_key_fs_hex_encodes_doi_slash_and_rejects_path_like_ids(self):
        doi = "NPL:10.1109/ICDAR.2017.347"
        self.assertEqual(
            VALIDATOR.recheck_task_key_fs(doi),
            "~4E504C3A31302E313130392F49434441522E323031372E333437",
        )
        self.assertIsNotNone(
            VALIDATOR.RECHECK_TASK_RE.fullmatch(f"reply-compare:oa_03:{doi}")
        )
        self.assertEqual(VALIDATOR.recheck_task_key_fs("CN123A"), "CN123A")
        for invalid_doc_id in (
            "NPL:foo/../../bar",
            "NPL:10.1109/foo/../../bar",
            "NPL:10.1109//foo",
            "NPL:10.1109/foo?bar",
            "NPL:10.1109/foo\\bar",
        ):
            with self.assertRaises(ValueError):
                VALIDATOR.recheck_task_key_fs(invalid_doc_id)

    def enable_unique_hypothesis_recheck(self):
        self.json_path("amendment_review").write_text(json.dumps(self.amendment()), encoding="utf-8")
        amendment_path, task_info, feature_path, compare_path, judge_path = self.enable_material_recheck()
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment["claims_basis"]["kind"] = "hypothetical"
        amendment["clarity_support"] = {
            "outcome": "serious_issue", "affected_claim_numbers": [1], "basis_files": ["original_description"],
        }
        amendment["hypothesis"] = {
            "status": "unique", "affected_claim_numbers": [1],
            "affected_claims": [{"claim_number": 1, "full_text": self.claims[0]["text"]}],
        }
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        precheck_path = self.root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
        precheck = json.loads(precheck_path.read_text(encoding="utf-8"))
        precheck["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        precheck_path.write_text(json.dumps(precheck), encoding="utf-8")
        precheck_sha = hashlib.sha256(precheck_path.read_bytes()).hexdigest()
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        judge["precheck_sha256"] = precheck_sha
        judge_path.write_text(json.dumps(judge), encoding="utf-8")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review["precheck_sha256"] = precheck_sha
        review_path.write_text(json.dumps(review), encoding="utf-8")
        output = self.root / VALIDATOR.expected_output(self.round_id, "negative")
        output.write_text(
            "关于修改文本的审查\n\n修改文本存在严重清楚性或支持性问题。\n权利要求1：1. device\n\n" + self.markdown("negative"),
            encoding="utf-8",
        )
        attempt_output = self.root / self.state["tasks"]["reply:oa_03"]["attempts"][0]["output_file"]
        attempt_output.write_bytes(output.read_bytes())
        self.save_state()
        return amendment_path, task_info, feature_path, compare_path, judge_path

    def set_unique_hypothesis_overcome_output(self, include_section=True):
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["outcome"] = "overcome"
        review["reply_plan"][0]["disposition"] = "overcome"
        review["reply_plan"][0]["assessment"] = {"kind": "overcome_reason", "text": "现有理由不足。"}
        review_path.write_text(json.dumps(review), encoding="utf-8")
        negative = self.root / VALIDATOR.expected_output(self.round_id, "negative")
        negative.unlink(missing_ok=True)
        output_file = VALIDATOR.expected_output(self.round_id, "overcome")
        output = self.root / output_file
        preface = "关于修改文本的审查\n\n修改文本存在严重清楚性或支持性问题。\n权利要求1：1. device\n\n" if include_section else ""
        content = preface + self.markdown("overcome")
        reply = self.state["tasks"]["reply:oa_03"]["attempts"][0]
        attempt_output = self.root / reply["output_file"]
        attempt_output.write_text(content, encoding="utf-8")
        output.write_text(content, encoding="utf-8")
        result_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        reply["delivery_file"] = output_file
        reply["result_sha256"] = result_sha
        self.state["reply_rounds"][self.round_id]["selected_reply"]["output_file"] = output_file
        self.state["reply_rounds"][self.round_id]["selected_reply"]["attempt_output_file"] = reply["output_file"]
        self.state["reply_rounds"][self.round_id]["selected_reply"]["result_sha256"] = result_sha
        self.save_state()

    def test_unique_serious_overcome_accepts_opening_amendment_section(self):
        self.enable_unique_hypothesis_recheck()
        self.set_unique_hypothesis_overcome_output()
        self.assertEqual(self.errors(), [])

    def test_unique_serious_overcome_requires_opening_amendment_section(self):
        self.enable_unique_hypothesis_recheck()
        self.set_unique_hypothesis_overcome_output(include_section=False)
        self.assertTrue(any("independent opening review section" in error for error in self.errors()))

    def test_unique_hypothesis_requires_complete_claims_task_info_and_independent_section(self):
        amendment_path, task_info, _feature, _compare, _judge = self.enable_unique_hypothesis_recheck()
        self.assertEqual(self.errors(), [])
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment["hypothesis"]["affected_claims"] = [{"claim_number": 1}]
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("hypothetical claim needs full_text" in error for error in self.errors()))
        amendment_path, task_info, _feature, _compare, _judge = self.enable_unique_hypothesis_recheck()
        task_info_data = json.loads(task_info.read_text(encoding="utf-8"))
        task_info_data["claims"][0]["text"] = "1. wrong device"
        task_info.write_text(json.dumps(task_info_data), encoding="utf-8")
        self.state["reply_rounds"][self.round_id]["oa_task_info_sha256"] = hashlib.sha256(task_info.read_bytes()).hexdigest()
        self.rebuild_binding()
        self.assertTrue(any("task_info hypothetical claim 1" in error for error in self.errors()))
        self.enable_unique_hypothesis_recheck()
        output = self.root / VALIDATOR.expected_output(self.round_id, "negative")
        output.write_text(self.markdown("negative"), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("independent pre-reply review section" in error for error in self.errors()))

    def stop_at_amendment(self, status):
        round_state = self.state["reply_rounds"][self.round_id]
        round_state["status"] = status
        round_state.pop("selected_reply_precheck", None)
        round_state.pop("selected_reply_review", None)
        round_state.pop("selected_reply", None)
        for task_key in ("reply-review-precheck:oa_03", "reply-review:oa_03", "reply:oa_03"):
            task = self.state["tasks"].get(task_key)
            if not isinstance(task, dict):
                continue
            task.pop("selected_attempt", None)
            task["status"] = "failed"
            for attempt in task.get("attempts", []):
                if isinstance(attempt, dict):
                    attempt["status"] = "failed"
        for outcome in VALIDATOR.OUTPUT_NAMES:
            (self.root / VALIDATOR.expected_output(self.round_id, outcome)).unlink(missing_ok=True)
        self.save_state()

    def test_blocked_input_gate_stops_reply_review_and_markdown(self):
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment["statement_claim_checks"][0]["comparison"] = "substantive_mismatch"
        amendment["gate"] = {"status": "blocked_input"}
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        self.stop_at_amendment("blocked")
        self.assertEqual(self.errors(), [])
        self.state["reply_rounds"][self.round_id]["selected_reply_review"] = {"task_key": "reply-review:oa_03"}
        self.assertTrue(any("cannot select reply-review/reply" in error for error in self.errors()))

    def test_hard_gate_preserves_failed_downstream_history(self):
        self.build("negative")
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment["statement_claim_checks"][0]["comparison"] = "substantive_mismatch"
        amendment["gate"] = {"status": "blocked_input"}
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        self.stop_at_amendment("blocked")
        self.assertEqual(self.errors(), [])
        for task_key in ("reply-review:oa_03", "reply:oa_03"):
            task = self.state["tasks"][task_key]
            self.assertEqual(task.get("status"), "failed")
            self.assertNotIn("selected_attempt", task)
            self.assertTrue(task.get("attempts"))
            self.assertTrue(all(item.get("status") == "failed" for item in task["attempts"]))
            task["status"] = "interrupted"
            for item in task["attempts"]:
                item["status"] = "interrupted"
        self.save_state()
        self.assertEqual(self.errors(), [])

    def test_hard_gate_rejects_active_or_completed_downstream_history(self):
        mutations = {
            "selected": lambda task: task.__setitem__("selected_attempt", "attempt_001"),
            "task_running": lambda task: task.__setitem__("status", "running"),
            "attempt_running": lambda task: task["attempts"][0].__setitem__("status", "running"),
            "task_completed": lambda task: task.__setitem__("status", "completed"),
            "attempt_completed": lambda task: task["attempts"][0].__setitem__("status", "completed"),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                self.build("negative")
                amendment_path = self.json_path("amendment_review")
                amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
                amendment["statement_claim_checks"][0]["comparison"] = "substantive_mismatch"
                amendment["gate"] = {"status": "blocked_input"}
                amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
                self.stop_at_amendment("blocked")
                mutate(self.state["tasks"]["reply-review:oa_03"])
                self.save_state()
                self.assertTrue(any("hard amendment gate" in error for error in self.errors()))

    def test_hard_gate_rejects_downstream_running_marker(self):
        self.build("negative")
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment["statement_claim_checks"][0]["comparison"] = "substantive_mismatch"
        amendment["gate"] = {"status": "blocked_input"}
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        self.stop_at_amendment("blocked")
        self.state["running_tasks"] = [{"task_key": "reply-review:oa_03"}]
        self.save_state()
        self.assertTrue(any("hard amendment gate forbids downstream running task" in error for error in self.errors()))

    def test_ambiguous_unknown_and_unreliable_amendment_states_stop(self):
        amendment_path = self.json_path("amendment_review")
        for label, change in (
            ("ambiguous", lambda value: value["hypothesis"].update(status="ambiguous")),
            ("unreliable", lambda value: value["hypothesis"].update(status="unreliable")),
            ("unknown", lambda value: value.update(materiality={"status": "unknown", "reasons": [], "requires_existing_evidence_recheck": False})),
            ("serious", lambda value: value.update(clarity_support={"outcome": "serious_issue", "affected_claim_numbers": [1], "basis_files": ["original_description"]})),
        ):
            with self.subTest(label=label):
                amendment = self.amendment()
                change(amendment)
                amendment["gate"] = {"status": "blocked_full_review"}
                amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
                self.stop_at_amendment("awaiting_full_review")
                self.assertEqual(self.errors(), [])
                output = self.root / VALIDATOR.expected_output(self.round_id, "negative")
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text("forbidden", encoding="utf-8")
                self.assertTrue(any("must not generate Markdown" in error for error in self.errors()))
                output.unlink()

    def test_non_substantive_difference_is_mixed_draft_with_opening_prompt(self):
        self.build("mixed")
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment["statement_claim_checks"][0]["comparison"] = "non_substantive_difference"
        amendment["non_substantive_differences"] = [{"claim_number": 1, "difference": "标点差异"}]
        amendment["gate"] = {"status": "draft_only"}
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        self.rebuild_binding()
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review_path.write_text(json.dumps(review), encoding="utf-8")
        output = self.root / VALIDATOR.expected_output(self.round_id, "mixed")
        content = "【复核注：权利要求1存在非实质书写差异：标点差异；请复核。】\n\n" + self.markdown("mixed")
        attempt_output = self.root / self.state["tasks"]["reply:oa_03"]["attempts"][0]["output_file"]
        attempt_output.write_text(content, encoding="utf-8")
        output.write_text(content, encoding="utf-8")
        self.save_state()
        self.rebuild_binding()
        self.assertEqual(self.errors(), [])
        output.write_text(self.markdown("mixed"), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("ordered opening review prompts" in error for error in self.errors()))

    def test_draft_only_cannot_hide_an_overcome_at_reply_reviewed_checkpoint(self):
        self.build("mixed")
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment["statement_claim_checks"][0]["comparison"] = "non_substantive_difference"
        amendment["non_substantive_differences"] = [{"claim_number": 1, "difference": "标点差异"}]
        amendment["gate"] = {"status": "draft_only"}
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review["outcome"] = "overcome"
        review["reply_plan"][0]["disposition"] = "overcome"
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        self.state["reply_rounds"][self.round_id]["status"] = "reply_reviewed"
        self.state["reply_rounds"][self.round_id].pop("selected_reply")
        self.state["tasks"].pop("reply:oa_03")
        (self.root / VALIDATOR.expected_output(self.round_id, "mixed")).unlink()
        self.assertTrue(any("draft_only amendment gate permits only mixed draft" in error for error in self.errors()))

    def test_material_recheck_rejects_unhashed_claims_and_unselected_evidence(self):
        _amendment, task_info, _feature, compare, _judge = self.enable_material_recheck()
        payload = json.loads(task_info.read_text(encoding="utf-8"))
        payload["claims"] = [{"claim_number": 1, "type": "independent", "category": "device", "text": "changed"}]
        task_info.write_text(json.dumps(payload), encoding="utf-8")
        self.state["reply_rounds"][self.round_id]["oa_task_info_sha256"] = hashlib.sha256(task_info.read_bytes()).hexdigest()
        self.rebuild_binding()
        self.assertTrue(any("claims must match amendment claims_basis hash" in error for error in self.errors()))
        self.enable_material_recheck()
        fake = self.root / "attempts/unselected/attempt_001/result.json"
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text("{}", encoding="utf-8")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["reply_plan"][0]["evidence_files"] = [str(fake.relative_to(self.root))]
        review["prior_art_fulltext_files"] = [str(fake.relative_to(self.root))]
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        errors = self.errors()
        self.assertTrue(any("selected fetch artifact" in error for error in errors))
        self.assertTrue(any("selected compare/judge outputs" in error for error in errors))

    def test_material_recheck_full_route_uses_selected_round_pointers_without_root_compare(self):
        self.enable_material_recheck()
        self.state["reply_rounds"][self.round_id].pop("selected_evidence_recheck")
        self.assertTrue(any("requires selected_evidence_recheck" in error for error in self.errors()))
        self.enable_material_recheck()
        self.bind_selected_oa_citations()
        self.state["tasks"].pop("compare_D1")
        self.state["tasks"].pop("judge")
        # Full rechecks establish each document from the selected OA Fetch and
        # selected reply Compare.  They do not require a baseline root chain.
        self.assertEqual(self.errors(), [])

    def test_material_recheck_covers_all_selected_root_judge_d1_d2(self):
        self.enable_material_recheck()
        judge_path = self.root / "attempts/judge/attempt_001/result.json"
        judge_path.parent.mkdir(parents=True, exist_ok=True)
        judge_path.write_text(json.dumps({
            "task_key": "judge", "attempt_id": "attempt_001", "closest_prior_art_id": "D1", "secondary_prior_art_ids": ["D2"],
            "compare_result_files": ["attempts/compare_D1_oa_03/attempt_001/result.json"],
        }), encoding="utf-8")
        self.state["tasks"]["judge"] = {"agent": "judge", "selected_attempt": "attempt_001", "attempts": [{
            "attempt_id": "attempt_001", "status": "completed", "attempt_dir": "attempts/judge/attempt_001", "output_file": str(judge_path.relative_to(self.root)),
        }]}
        self.save_state()
        self.assertTrue(any("cover every selected root-judge D1/D2" in error for error in self.errors()))

    def test_reply_and_case_document_tasks_cannot_be_unbound(self):
        self.state["tasks"]["reply:oa_04"] = {"agent": "reply", "attempts": []}
        self.state["tasks"]["case-document:oa_04:original_claims"] = {"agent": "fetch", "attempts": []}
        self.state["tasks"]["reply"] = {"agent": "reply", "attempts": []}
        errors = self.errors()
        self.assertTrue(any("reply:oa_04" in error and "no reply_round binding" in error for error in errors))
        self.assertTrue(any("case-document:oa_04:original_claims" in error and "no reply_round binding" in error for error in errors))
        self.assertTrue(any("'reply' has invalid or unbound namespace" in error for error in errors))

    def test_reply_tasks_cannot_bypass_a_missing_reply_rounds_section(self):
        self.state.pop("reply_rounds")
        errors = self.errors()
        self.assertTrue(any("amendment-review:oa_03" in error and "no reply_round binding" in error for error in errors))

    def test_case_document_cannot_be_registered_as_prior_art_document(self):
        self.state["documents"] = {"case-document:oa_03:previous_office_action": {"task_key": "case-document:oa_03:previous_office_action"}}
        self.assertTrue(any("must not contain a case_document task" in error for error in self.errors()))
        self.state["documents"] = {"D1": {"f_result_file": "attempts/case_document_oa_03_original_claims/attempt_001/result.json"}}
        self.assertTrue(any("must not point to a case_document attempt" in error for error in self.errors()))

    def test_case_document_cannot_be_registered(self):
        self.state["documents"] = {
            "D1": {"provenance": {"source_task": "case-document:oa_03:original_claims"}}
        }
        self.assertTrue(any("must not contain a case_document task" in error for error in self.errors()))

    def test_raw_reply_input_cannot_be_selected_as_prior_art_fulltext(self):
        manifest = json.loads((self.root / self.manifest_file).read_text(encoding="utf-8"))
        raw_input = next(item["copy_path"] for item in manifest["inputs"] if item["role"] == "original_claims")
        fetch_path = self.json_path("fetch_D1")
        fetch = json.loads(fetch_path.read_text(encoding="utf-8"))
        fetch["file_path"] = raw_input
        fetch["char_count"] = len((self.root / raw_input).read_text(encoding="utf-8"))
        fetch_path.write_text(json.dumps(fetch), encoding="utf-8")
        self.assertTrue(any("cannot be selected as prior-art fulltext" in error for error in self.errors()))

    def test_reply_cannot_use_a_newly_selected_prior_art_document(self):
        fetch_path = self.json_path("fetch_D2")
        fulltext = fetch_path.parent / "artifacts" / "fulltext.md"
        fulltext.parent.mkdir(parents=True, exist_ok=True)
        fulltext.write_text("selected D2 fulltext", encoding="utf-8")
        result = json.loads(self.json_path("fetch_D1").read_text(encoding="utf-8"))
        result.update({
            "task_key": "fetch_D2", "doc_id": "D2", "file_path": str(fulltext.relative_to(self.root)),
            "char_count": len("selected D2 fulltext"),
        })
        fetch_path.write_text(json.dumps(result), encoding="utf-8")
        self.state["tasks"]["fetch_D2"] = {
            "agent": "fetch", "selected_attempt": "attempt_001", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": str(fetch_path.parent.relative_to(self.root)),
                "output_file": str(fetch_path.relative_to(self.root)),
            }],
        }
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["prior_art_fulltext_files"] = [str(fulltext.relative_to(self.root))]
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("selected fetch artifact from pre-existing D1/D2" in error for error in self.errors()))

    def test_final_rejects_review_note_and_positive_expression(self):
        output = self.root / VALIDATOR.expected_output(self.round_id, "negative")
        output.write_text(self.markdown("negative") + "\n【复核注：待核对】\n申请人意见成立。\n", encoding="utf-8")
        self.rebuild_binding()
        errors = self.errors()
        self.assertTrue(any("cannot contain review notes" in error for error in errors))
        self.assertTrue(any("cannot affirm" in error for error in errors))

    def test_positive_applicant_variants_and_nonfinal_conclusion_are_rejected(self):
        output = self.root / VALIDATOR.expected_output(self.round_id, "negative")
        for phrase in ("申请人的陈述正确。", "申请人主张成立。", "申请人所述有理。", "申请人的理由应予采纳。", "申请人的上述意见正确。", "申请人相关主张成立。", "申请人所作陈述有理。", "上述陈述正确。", "该主张成立。", "相关理由充分。"):
            with self.subTest(phrase=phrase):
                output.write_text(self.markdown("negative") + "\n" + phrase + "\n", encoding="utf-8")
                self.rebuild_binding()
                self.assertTrue(any("cannot affirm applicant opinion" in error for error in self.errors()))
        output.write_text(self.markdown("negative") + "\n补充文字。\n", encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("must end with the negative conclusion" in error for error in self.errors()))
        for phrase in ("申请人意见不成立，申请人的意见不具有说服力。", "申请人的上述意见不具有说服力。", "申请人所作主张不成立。"):
            with self.subTest(phrase=phrase):
                self.assertIsNone(VALIDATOR.POSITIVE_OPINION_RE.search(phrase))

    def test_markdown_rejects_missing_applicant_summary_and_misplaced_mixed_note(self):
        output = self.root / VALIDATOR.expected_output(self.round_id, "negative")
        output.write_text(self.markdown("negative").replace("（1）D1", "（2）D1"), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("applicant summaries" in error for error in self.errors()))
        self.build("mixed")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["points"] = [{"point_id": 1, "argument_summary": "一"}, {"point_id": 2, "argument_summary": "二"}]
        review["reply_plan"] = [
            {"point_id": 1, "disposition": "review_note", "assessment": {"kind": "review_reason", "text": "需复核。"}, "evidence_files": []},
            {"point_id": 2, "disposition": "negative", "assessment": {"kind": "negative_reason", "text": "已有证据足够。"}, "evidence_files": ["attempts/compare_D1_oa_03/attempt_001/result.json"]},
        ]
        review_path.write_text(json.dumps(review), encoding="utf-8")
        output = self.root / VALIDATOR.expected_output(self.round_id, "mixed")
        output.write_text("""对申请人意见的答复

申请人认为：

（1）第一点。

（2）第二点。

对此，审查员答复如下：

针对（1）需要说明。

针对（2）【复核注：此处的注释不能代替第一点。】
""", encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("mixed 1 needs an inline review note" in error for error in self.errors()))

    def test_overcome_rejects_positive_applicant_assessment(self):
        self.build("overcome")
        output = self.root / VALIDATOR.expected_output(self.round_id, "overcome")
        output.write_text(self.markdown("overcome") + "\n申请人意见具有说服力。\n", encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("cannot affirm applicant opinion" in error for error in self.errors()))
        output.write_text("申请人意见克服分析\n\n仅作中性说明。\n", encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("grounded in existing evidence" in error for error in self.errors()))

    def test_markdown_table_is_rejected_even_without_a_leading_pipe(self):
        output = self.root / VALIDATOR.expected_output(self.round_id, "negative")
        output.write_text(self.markdown("negative") + "\n项目 | 结论\n--- | ---\nD1 | 否定\n", encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("must not contain a table" in error for error in self.errors()))

    def test_markdown_rejects_bold_and_footnotes(self):
        output = self.root / VALIDATOR.expected_output(self.round_id, "negative")
        for marker in ("**加粗**", "__加粗__", "脚注[^1]", "[^1]: 脚注定义"):
            with self.subTest(marker=marker):
                output.write_text(self.markdown("negative") + "\n" + marker + "\n", encoding="utf-8")
                self.rebuild_binding()
                errors = self.errors()
                self.assertTrue(any("Markdown bold" in error for error in errors) if "加粗" in marker else True)
                self.assertTrue(any("footnotes" in error for error in errors) if "脚注" in marker else True)

    def test_mixed_requires_draft_filename_and_no_conclusion(self):
        self.build("mixed")
        self.assertEqual(self.errors(), [])
        output = self.root / VALIDATOR.expected_output(self.round_id, "mixed")
        output.write_text(self.markdown("mixed") + "\n综上，申请人的意见不具有说服力。\n", encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("must not contain a conclusion" in error for error in self.errors()))

    def test_overcome_and_unassessable_handoff(self):
        self.build("overcome")
        self.assertEqual(self.errors(), [])
        self.build("unassessable")
        self.assertEqual(self.errors(), [])

    def test_resume_checkpoint_keeps_selected_review_without_markdown(self):
        self.state["reply_rounds"][self.round_id]["status"] = "reply_reviewed"
        self.state["reply_rounds"][self.round_id].pop("selected_reply")
        self.state["tasks"].pop("reply:oa_03")
        output = self.root / VALIDATOR.expected_output(self.round_id, "negative")
        output.unlink()
        self.assertEqual(self.errors(), [])

    def test_unified_workflow_validator_checks_reply_round(self):
        self.state.update({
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
        self.save_state()
        self.assertEqual(WORKFLOW.validate_task_workspace(self.root), [])

    def test_unified_workflow_validator_rejects_selected_case_document_symlink_structured(self):
        self.build("negative")
        target = self.root / self.state["reply_rounds"][self.round_id]["selected_case_documents"]["amended_claims"]["file_path"]
        moved = target.with_name(target.name + ".moved")
        try:
            target.rename(moved)
            target.symlink_to(moved)
        except (OSError, NotImplementedError) as exc:
            if moved.exists():
                moved.rename(target)
            self.skipTest(f"symlinks unavailable: {exc}")
        try:
            errors = WORKFLOW.validate_task_workspace(self.root)
            self.assertTrue(errors)
            self.assertTrue(any("selected case-document" in error or "normalized Markdown" in error for error in errors), errors)
            self.assertFalse(any("Traceback" in error or "KeyError" in error for error in errors), errors)
        finally:
            target.unlink()
            moved.rename(target)

    def test_unified_workflow_validator_checks_material_recheck_namespace(self):
        self.enable_material_recheck()
        self.state.update({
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
        self.save_state()
        self.assertEqual(WORKFLOW.validate_task_workspace(self.root), [])

    def test_new_common_knowledge_basis_requires_full_review(self):
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["common_knowledge"] = {"used_in_prior_office_action": False, "evidence_status": "needs_review"}
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("new common-knowledge basis" in error for error in self.errors()))

    def test_common_knowledge_prior_usage_requires_strict_boolean(self):
        review_path = self.json_path("reply_review")
        for value in (None, "true", 1):
            with self.subTest(value=value):
                self.build("negative")
                review = json.loads(review_path.read_text(encoding="utf-8"))
                if value is None:
                    review["common_knowledge"].pop("used_in_prior_office_action")
                else:
                    review["common_knowledge"]["used_in_prior_office_action"] = value
                review_path.write_text(json.dumps(review), encoding="utf-8")
                self.rebuild_binding()
                self.assertTrue(any("used_in_prior_office_action must be boolean" in error for error in self.errors()))

    def test_requires_full_review_common_knowledge_cannot_be_negative(self):
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["common_knowledge"] = {"used_in_prior_office_action": True, "evidence_status": "requires_full_review"}
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("common-knowledge requires full review" in error for error in self.errors()))

    def test_unchallenged_prior_common_knowledge_needs_no_evidence_review(self):
        self.enable_material_recheck()
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["common_knowledge"] = {"used_in_prior_office_action": True, "evidence_status": "presumed_established"}
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()
        self.assertEqual(self.errors(), [])
        review["common_knowledge"]["used_in_prior_office_action"] = False
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.save_state()
        self.assertTrue(any("must come from the prior office action" in error for error in self.errors()))

    def test_ordinary_reply_review_cannot_use_presumed_common_knowledge(self):
        self.enable_material_recheck()
        judge_path = self.root / "attempts/judge/attempt_001/result.json"
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        judge["common_knowledge"] = {
            "used_in_prior_office_action": False, "evidence_status": "presumed_established",
        }
        judge_path.write_text(json.dumps(judge), encoding="utf-8")
        self.save_state()
        self.assertTrue(any("ordinary judge cannot use presumed common knowledge" in error for error in self.errors()))

    def test_ordinary_common_knowledge_sufficiency_requires_evidence(self):
        self.enable_material_recheck()
        judge_path = self.root / "attempts/judge/attempt_001/result.json"
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        judge["common_knowledge"] = {
            "used_in_prior_office_action": True, "evidence_status": "sufficient", "evidence_files": [],
        }
        judge_path.write_text(json.dumps(judge), encoding="utf-8")
        self.save_state()
        self.assertTrue(any("common-knowledge sufficiency requires evidence" in error for error in self.errors()))

    def test_ordinary_judge_shared_gate_rejects_presumed_without_evidence(self):
        self.enable_material_recheck()
        judge_path = self.root / "attempts/judge/attempt_001/result.json"
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        judge["common_knowledge"] = {
            "used_in_prior_office_action": True,
            "evidence_status": "presumed_established",
            "evidence_files": [],
        }
        judge_path.write_text(json.dumps(judge), encoding="utf-8")
        self.save_state()
        errors = []
        VALIDATOR.selected_root_result(self.root, self.state, "judge", "judge", errors)
        self.assertTrue(any("ordinary judge cannot use presumed common knowledge" in error for error in errors), errors)

    def test_missing_existing_common_knowledge_evidence_requires_mixed_draft(self):
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["common_knowledge"] = {"used_in_prior_office_action": True, "evidence_status": "needs_review"}
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("requires mixed draft" in error for error in self.errors()))

    def test_minor_clarity_support_issue_requires_mixed_draft(self):
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment["clarity_support"]["outcome"] = "minor_issue"
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("minor Article 33" in error for error in self.errors()))

    def test_article_33_and_support_cannot_rely_on_abstract_or_skip_original_parts(self):
        self.build("mixed")
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment["article_33"] = {"outcome": "minor_issue", "affected_claim_numbers": [1], "basis_files": ["original_abstract"]}
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("basis cannot use abstract material" in error for error in self.errors()))
        amendment["article_33"]["basis_files"] = ["original_publication"]
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("must use original claims/description first" in error for error in self.errors()))

    def test_amendment_review_sha256_rejects_manifest_hash(self):
        """Using input_manifest_sha256 as amendment_review_sha256 must be caught."""
        self.build("negative")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = self.manifest_sha
        review_path.write_text(json.dumps(review), encoding="utf-8")
        self.rebuild_binding()
        self.assertTrue(any("amendment_review_sha256 mismatch" in error for error in self.errors()))


    def test_completed_reply_task_without_selected_attempt_fails(self):
        """Reply V1 task status=completed without selected_attempt must fail reply round validation."""
        self.state["tasks"]["amendment-review:oa_03"]["status"] = "completed"
        self.state["tasks"]["amendment-review:oa_03"].pop("selected_attempt", None)
        self.save_state()
        errors = []
        VALIDATOR.validate_reply_task_bindings(self.root, self.state, self.state["reply_rounds"], errors)
        self.assertTrue(any("status=completed must have selected_attempt" in error for error in errors),
                        "completed reply task without selected_attempt must fail")

    def test_failed_reply_task_without_selected_attempt_is_valid(self):
        """Reply V1 task status=failed without selected_attempt must pass."""
        self.state["tasks"]["amendment-review:oa_03"]["status"] = "failed"
        self.state["tasks"]["amendment-review:oa_03"].pop("selected_attempt", None)
        self.save_state()
        errors = []
        VALIDATOR.validate_reply_task_bindings(self.root, self.state, self.state["reply_rounds"], errors)
        self.assertFalse(any("status=completed must have selected_attempt" in error for error in errors),
                         "failed reply task without selected_attempt must pass")

    def test_draft_only_rejects_evidence_recheck_pointers(self):
        """Draft-only gate must not coexist with evidence recheck state."""
        amendment_path = self.json_path("amendment_review")
        amendment = json.loads(amendment_path.read_text(encoding="utf-8"))
        amendment["statement_claim_checks"][0]["comparison"] = "non_substantive_difference"
        amendment["non_substantive_differences"] = [{"claim_number": 1, "difference": "标点差异"}]
        amendment["gate"] = {"status": "draft_only"}
        amendment_path.write_text(json.dumps(amendment), encoding="utf-8")
        review_path = self.json_path("reply_review")
        review = json.loads(review_path.read_text(encoding="utf-8"))
        review["amendment_review_sha256"] = hashlib.sha256(amendment_path.read_bytes()).hexdigest()
        review_path.write_text(json.dumps(review), encoding="utf-8")
        round_state = self.state["reply_rounds"][self.round_id]
        round_state["oa_task_info_file"] = "reply_rounds/oa_03_reply/oa_03_task_info.json"
        round_state["oa_task_info_sha256"] = "1" * 64
        round_state["selected_evidence_recheck"] = {
            "existing_doc_ids": ["D1"],
            "feature": {"task_key": "reply-feature:oa_03", "attempt_id": "attempt_001", "result_file": "attempts/reply_feature_oa_03/attempt_001/result.json"},
            "compares": [],
            "judge": {"task_key": "reply-judge:oa_03", "attempt_id": "attempt_001", "result_file": "attempts/reply_judge_oa_03/attempt_001/result.json"},
        }
        self.save_state()
        self.assertTrue(any("only material changes may create" in error for error in self.errors()))

    def test_selected_attempt_requires_registered_anchor_hash(self):
        attempt = self.state["tasks"]["amendment-review:oa_03"]["attempts"][0]
        attempt.pop("claim_anchor_sha256")
        self.save_state()

        errors = self.errors()

        self.assertTrue(any("state attempt claim_anchor_sha256 mismatch" in error for error in errors))


class ClaimAnchorExtractionTest(unittest.TestCase):
    """Focused unit coverage for deterministic claim-anchor extraction."""

    def test_labelled_claims_are_always_recognized(self):
        text = "权利要求1：一种设备。\nclaim 2: The device of claim 1.\n"
        claims = CLAIM_ANCHOR.extract_complete_claims(text, explicit_only=True)
        self.assertEqual(set(claims), {1, 2})

    def test_unlabelled_claim_in_local_claims_block_is_recognized(self):
        authority = {1: "1. 一种通信方法，包括接收信号和处理信号。"}
        text = "修改后的权利要求书：\n1、一种通信方法，其特征在于包括接收信号、处理信号和校验步骤。\n"
        claims = CLAIM_ANCHOR.extract_complete_claims(
            text, explicit_only=True, authority_claims=authority,
        )
        self.assertIn(1, claims)

    def test_unlabelled_claim_with_authority_coverage_is_recognized(self):
        authority = {1: "1. 一种通信方法，包括接收信号和处理信号。"}
        text = "1、一种通信方法，包括接收信号和处理信号。\n"
        claims = CLAIM_ANCHOR.extract_complete_claims(
            text, explicit_only=True, authority_claims=authority,
        )
        self.assertEqual(set(claims), {1})

    def test_adjacent_unlabelled_claim_sequence_is_recognized(self):
        authority = {
            1: "1. 一种设备，包括处理器和传感器。",
            2: "2. 根据权利要求1所述的设备，其中传感器为光学传感器。",
        }
        text = (
            "1、一种设备，包括处理器、传感器和通信接口。\n"
            "2、根据权利要求1所述的设备，其中传感器为光学传感器。\n"
        )
        claims = CLAIM_ANCHOR.extract_complete_claims(
            text, explicit_only=True, authority_claims=authority,
        )
        self.assertEqual(set(claims), {1, 2})

    def test_numbered_opinions_do_not_inherit_global_claim_context(self):
        authority = {
            1: "1. 一种设备，包括处理器。",
            2: "2. 根据权利要求1所述的设备。",
            3: "3. 一种通信方法，包括接收模块。",
        }
        text = (
            "权利要求书\n"
            "1、申请人认为现有技术未公开相关特征。\n"
            "2、本申请主张修改具有显著效果。\n"
            "3、对比文件1未披露必要技术方案。\n"
        )
        claims = CLAIM_ANCHOR.extract_complete_claims(
            text, explicit_only=True, authority_claims=authority,
        )
        self.assertEqual(claims, {})


class ClaimAnchorLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tempdir.name) / "workspace"
        self.workspace.mkdir()
        self.attempt_rel = Path("attempts/amendment_review_oa_03/attempt_001")
        (self.workspace / self.attempt_rel).mkdir(parents=True)
        self.statement_rel = Path("case_documents/applicant_statement.md")
        self.authority_rel = Path("case_documents/amended_claims.md")
        statement = self.workspace / self.statement_rel
        authority = self.workspace / self.authority_rel
        statement.parent.mkdir(parents=True)
        statement.write_text("权利要求1：一种设备，包括处理器。\n", encoding="utf-8")
        authority.write_text("1. 一种设备，包括处理器。\n", encoding="utf-8")
        self.state_path = self.workspace / "workflow_state.json"
        self._write_state("running", "running")

    def tearDown(self):
        self.tempdir.cleanup()

    def _write_state(self, task_status, attempt_status):
        tasks = {
            "amendment-review:oa_03": {
                "agent": "amendment-review",
                "status": task_status,
                "attempts": [{
                    "attempt_id": "attempt_001",
                    "status": attempt_status,
                    "attempt_dir": str(self.attempt_rel),
                }],
            },
        }
        selected_case_documents = {}
        for role, relative in (
            ("applicant_statement", self.statement_rel),
            ("amended_claims", self.authority_rel),
        ):
            task_key = f"case-document:oa_03:{role}"
            attempt_dir = Path("attempts") / f"case_document_oa_03_{role}" / "attempt_001"
            result_path = self.workspace / attempt_dir / "result.json"
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_path.write_text(json.dumps({
                "task_key": task_key,
                "attempt_id": "attempt_001",
                "case_document_role": role,
            }), encoding="utf-8")
            result_sha = hashlib.sha256(result_path.read_bytes()).hexdigest()
            file_sha = hashlib.sha256((self.workspace / relative).read_bytes()).hexdigest()
            tasks[task_key] = {
                "agent": "fetch",
                "reply_round_id": "oa_03_reply",
                "selected_attempt": "attempt_001",
                "attempts": [{
                    "attempt_id": "attempt_001",
                    "status": "completed",
                    "attempt_dir": str(attempt_dir),
                    "output_file": str(result_path.relative_to(self.workspace)),
                    "result_sha256": result_sha,
                }],
            }
            selected_case_documents[role] = {
                "task_key": task_key,
                "attempt_id": "attempt_001",
                "result_file": str(result_path.relative_to(self.workspace)),
                "result_sha256": result_sha,
                "file_path": str(relative),
                "file_sha256": file_sha,
            }
        state = {
            "tasks": tasks,
            "reply_rounds": {
                "oa_03_reply": {
                    "selected_case_documents": selected_case_documents,
                },
            },
        }
        ensure_selection_snapshots(self.workspace, state, VALIDATOR.SECURITY)
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

    def _run_cli(self, attempt_dir=None, statement=None, authority=None):
        command = [
            sys.executable, "-B", str(ROOT / "scripts/claim_anchor.py"),
            "--task-key", "amendment-review:oa_03",
            "--attempt-id", "attempt_001",
            "--attempt-dir", str(attempt_dir or self.attempt_rel),
            "--applicant-statement", str(statement or self.statement_rel),
            "--authority", str(authority or self.authority_rel),
            "--workspace", str(self.workspace),
        ]
        return subprocess.run(command, capture_output=True, text=True)

    def test_cli_writes_only_the_registered_running_attempt(self):
        before = self.state_path.read_bytes()
        result = self._run_cli()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.workspace / self.attempt_rel / "claim_anchors.json").is_file())
        self.assertEqual(before, self.state_path.read_bytes())

    def test_cli_rejects_lifecycle_mismatch_and_overwrite(self):
        self._write_state("failed", "running")
        self.assertNotEqual(self._run_cli().returncode, 0)

        self._write_state("running", "failed")
        self.assertNotEqual(self._run_cli().returncode, 0)

        self._write_state("running", "running")
        self.assertEqual(self._run_cli().returncode, 0)
        anchor = self.workspace / self.attempt_rel / "claim_anchors.json"
        before = anchor.read_bytes()
        self.assertNotEqual(self._run_cli().returncode, 0)
        self.assertEqual(before, anchor.read_bytes())

    def test_cli_rejects_rogue_source_paths_before_writing_anchor(self):
        rogue_statement = self.workspace / "case_documents/rogue_statement.md"
        rogue_authority = self.workspace / "case_documents/rogue_authority.md"
        rogue_statement.write_text((self.workspace / self.statement_rel).read_text(), encoding="utf-8")
        rogue_authority.write_text((self.workspace / self.authority_rel).read_text(), encoding="utf-8")
        anchor = self.workspace / self.attempt_rel / "claim_anchors.json"
        for statement, authority in ((Path("case_documents/rogue_statement.md"), self.authority_rel), (self.statement_rel, Path("case_documents/rogue_authority.md"))):
            with self.subTest(source=(str(statement), str(authority))):
                self._write_state("running", "running")
                anchor.unlink(missing_ok=True)
                result = self._run_cli(statement=statement, authority=authority)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(anchor.exists())

    def test_atomic_writer_refuses_existing_target(self):
        anchor = self.workspace / self.attempt_rel / "claim_anchors.json"
        anchor.write_bytes(b"sealed")

        with self.assertRaises(FileExistsError):
            CLAIM_ANCHOR.write_atomically(anchor, {"schema_version": 1})

        self.assertEqual(anchor.read_bytes(), b"sealed")

    def test_cli_rejects_symlink_output(self):
        target = self.workspace / "outside.json"
        target.write_bytes(b"outside")
        anchor = self.workspace / self.attempt_rel / "claim_anchors.json"
        anchor.symlink_to(target)

        result = self._run_cli()

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(target.read_bytes(), b"outside")

    def test_cli_rejects_nonregistered_attempt_path(self):
        result = self._run_cli(
            Path("attempts/amendment_review_oa_03/attempt_002"),
        )
        self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
