"""Offline acceptance coverage for the Reply V1 evidence repair chain.

The fixtures in this module deliberately keep the root application claims and
the reply round claims separate.  The round is driven through the real stage
starter and candidate selector; only the semantic agent outputs are synthetic.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.reply_test_helpers import ensure_selection_snapshots, claim_features, comparison_rows, judge_legal_conclusions


ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


PREPARER = load_module("reply_repair_preparer", "scripts/prepare_reply_inputs.py")
AGENT_RESULT = load_module("reply_repair_agent_result", "scripts/prepare_agent_result.py")
EVIDENCE = load_module("reply_repair_evidence", "scripts/reply_evidence.py")
TASK_INFO = load_module("reply_repair_task_info", "scripts/build_reply_task_info.py")
STARTER = load_module("reply_repair_starter", "scripts/start_reply_stage_attempt.py")
CANDIDATE = load_module("reply_repair_candidate", "scripts/validate_reply_candidate.py")
UPDATER = load_module("reply_repair_state_updater", "scripts/update_workflow_state.py")
RECOVERY = load_module("reply_repair_recovery", "scripts/recovery_checkpoint.py")
VALIDATOR = load_module("reply_repair_round_validator", "scripts/validate_reply_round.py")
WORKFLOW = load_module("reply_repair_workflow_validator", "scripts/validate_workflow_contract.py")
ROUND_FIXTURE = load_module("reply_repair_round_fixture", "tests/test_validate_reply_round.py")
TOP_LEVEL = load_module("reply_repair_top_level", "tests/test_cf_top_level_contract.py")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


class ReplyRepairAcceptanceTest(unittest.TestCase):
    """Exercise the selected-OA -> reply chain in a temporary workspace."""

    def setUp(self):
        self.fixture = ROUND_FIXTURE.ReplyRoundValidationTest("runTest")
        self.fixture.setUp()
        self.root = self.fixture.root
        self.state_path = self.root / "workflow_state.json"
        self.round_id = self.fixture.round_id
        self.previous_starter_workspace = STARTER.WORKSPACE
        STARTER.WORKSPACE = self.root.parent.resolve()
        self._make_initial_workspace()

    def tearDown(self):
        STARTER.WORKSPACE = self.previous_starter_workspace
        self.fixture.tearDown()

    def _make_initial_workspace(self):
        fixture = self.fixture
        state = fixture.state
        state.update({
            "contract_version": 5,
            "revision": 0,
            "running_tasks": [],
            "search_source_priority": {"status": "pending"},
            "search_gap_exists": False,
            "search_gap_source_files": [],
            "gap_source_routes": {},
            "search_loops": {"novelty_search": {"status": "not_started"}},
            "paper_search_loops": {"novelty_search": {"status": "not_started"}},
        })
        round_state = state["reply_rounds"][self.round_id]
        round_state["status"] = "input_ready"
        for field in (
            "selected_amendment_review", "selected_reply_precheck", "selected_reply_review",
            "selected_reply", "selected_evidence_recheck", "oa_task_info_file",
            "oa_task_info_sha256", "oa_task_info_snapshot_file", "oa_citations_file",
            "oa_citations_sha256", "oa_citations_snapshot_file",
        ):
            round_state.pop(field, None)
        for task_key in (
            "amendment-review:oa_03", "reply-review-precheck:oa_03", "reply-review:oa_03",
            "reply:oa_03", "fetch_D1", "compare_D1", "feature", "judge",
        ):
            state["tasks"].pop(task_key, None)
        state.pop("documents", None)
        for family in (
            "amendment_review_oa_03", "reply_review_precheck_oa_03", "reply_review_oa_03",
            "reply_oa_03", "fetch_D1", "compare_D1", "feature", "judge",
            "reply_feature_oa_03", "reply_compare_oa_03_D1", "reply_judge_oa_03",
        ):
            shutil.rmtree(self.root / "attempts" / family, ignore_errors=True)
        for path in (self.root / "reply_rounds" / self.round_id).glob("*.md"):
            path.unlink()

        contents = {
            "applicant_statement": "Applicant statement\n" + "\n".join(
                f"Claim {number}: A device with feature {number}." for number in range(1, 7)
            ) + "\n",
            "amended_claims": "Claims\n" + "\n".join(
                f"{number}. A device with feature {number}." for number in range(1, 7)
            ) + "\n",
            "original_claims": "Original claims\n" + "\n".join(
                f"{number}. A device with feature {number}." for number in range(1, 7)
            ) + "\n",
            "previous_office_action": "Office action\nD1: CN112527848A\nD2: CN112699134A\n",
        }
        for role, content in contents.items():
            pointer = fixture.case_document_pointers[role]
            artifact = self.root / pointer["file_path"]
            artifact.write_text(content, encoding="utf-8")
            result_path = self.root / pointer["result_file"]
            result = json.loads(result_path.read_text(encoding="utf-8"))
            result.update({
                "file_path": str(artifact.relative_to(self.root)),
                "file_sha256": sha(artifact),
                "char_count": len(content),
            })
            write_json(result_path, result)
            pointer["file_sha256"] = sha(artifact)

        # The reply task_info builder hashes the normalized claim objects
        # produced by its extractor.  Keep the amendment fixture on that same
        # representation so its claims_basis is a valid source binding.
        fixture.claims = TASK_INFO.BUILDER.extract_claims(contents["amended_claims"])

        # A valid root task_info has ten claims; the round builder must leave it
        # byte-for-byte unchanged while producing a six-claim round task_info.
        root_fulltext = self.root / "root_target_fulltext.md"
        root_text = "Claims\n" + "\n".join(
            f"{number}. A root device feature {number}." for number in range(1, 11)
        ) + "\n"
        root_fulltext.write_text(root_text, encoding="utf-8")
        root_claims = TASK_INFO.BUILDER.extract_claims(root_text)
        root_info = {
            "task_id": "CN2024000001A",
            "publication_number": "CN2024000001A",
            "patent_title": "Root title",
            "claims": root_claims,
            "abstract": "root abstract",
            "ipc_classifications": ["A01B"],
            "applicant_type": "enterprise",
            "priority_dates": ["20190101"],
            "filing_date": "20200101",
            "publication_date": "20210101",
            "prior_art_cutoff_date": "20190101",
            "date_boundary_status": "confirmed",
            "target_fetch": {
                "task_key": "target_patent",
                "attempt_id": "attempt_001",
                "result_file": "attempts/target_patent/attempt_001/result.json",
                "fulltext_file": str(root_fulltext.relative_to(self.root)),
                "doc_id": "CN2024000001A",
            },
            "claims_source": TASK_INFO.BUILDER.claims_source_metadata(
                root_text, root_claims, str(root_fulltext.relative_to(self.root)), sha(root_fulltext)
            ),
        }
        write_json(self.root / "task_info.json", root_info)
        self.root_task_info_bytes = (self.root / "task_info.json").read_bytes()
        fixture.save_state()
        self.assertEqual(WORKFLOW.validate_task_workspace(self.root), [])

    def _run_candidate_apply(self, task_key: str, expected_revision: int):
        original_argv = sys.argv
        sys.argv = [
            "validate_reply_candidate.py", "--apply", "--expected-revision", str(expected_revision),
            "--task", str(self.root), "--candidate-task-key", task_key,
            "--candidate-attempt-id", "attempt_001",
        ]
        try:
            return CANDIDATE.main()
        finally:
            sys.argv = original_argv

    def _set_result_hash(self, task_key: str, result_file: str):
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        task = state["tasks"][task_key]
        attempt = next(item for item in task["attempts"] if item["attempt_id"] == "attempt_001")
        attempt["result_sha256"] = sha(self.root / result_file)
        write_json(self.state_path, state)

    def _amendment_candidate(self, result_file: str) -> None:
        result = self.fixture.amendment()
        result.update({
            "schema_version": 3,
            "amendment_changes": [
                {
                    "claim_number": number, "kinds": ["replace"],
                    "summary": "material claim wording", "basis_locations": [f"original_claims: claim {number}"],
                }
                for number in range(1, 7)
            ],
            "claim_change_type": "semantic_change",
            "claim_projection": [],
            "feature_reusable": False,
            "compare_reusable": False,
            "judge_recheck_required": True,
            "materiality": {
                "status": "material", "reasons": ["claim scope requires a complete evidence recheck"],
                "requires_existing_evidence_recheck": True,
            },
            "gate": {"status": "rerun_existing_evidence", "reason": "material claims require a complete evidence recheck"},
        })
        result["statement_complete_claim_numbers"] = list(range(1, 7))
        result["article_33"]["reasons"] = ["original filing supports the wording"]
        result["clarity_support"]["clarity"] = {
            "outcome": "clear", "affected_claim_numbers": [], "reasons": ["clear"],
        }
        result["clarity_support"]["support"] = {
            "outcome": "clear", "affected_claim_numbers": [], "reasons": ["supported"],
        }
        result["hypothesis"]["reason"] = "no hypothesis needed"
        write_json(self.root / result_file, result)
        self._set_result_hash("amendment-review:oa_03", result_file)

    def _precheck_candidate(self, result_file: str) -> None:
        amendment_file = self._round()["selected_amendment_review"]["result_file"]
        result = {
            "schema_version": 2,
            "phase": "precheck",
            "task_key": "reply-review-precheck:oa_03",
            "attempt_id": "attempt_001",
            "reply_round_id": self.round_id,
            "notice_round": 3,
            "application_number": "CN2024000001A",
            "input_manifest_file": self.fixture.manifest_file,
            "input_manifest_sha256": self.fixture.manifest_sha,
            "input_hashes": self.fixture.input_hashes,
            "amendment_review_file": amendment_file,
            "amendment_review_sha256": sha(self.root / amendment_file),
            "basis_ids": ["ck-1"],
            "points": [{
                "point_id": 1, "basis_id": "ck-1", "challenge_status": "none",
                "used_in_prior_office_action": True, "argument_summary": "applicant point",
                "claim_basis": "explicit", "argument_merit": "needs_recheck",
                "outcome_impact": "may_change", "chain_coverage": "covered",
            }],
            "route": "rerun_feature_compare_judge",
            "uses_new_prior_art": False,
            "automatic_search": False,
        }
        write_json(self.root / result_file, result)
        self._set_result_hash("reply-review-precheck:oa_03", result_file)

    def _review_candidate(self, result_file: str) -> None:
        amendment_file = self._round()["selected_amendment_review"]["result_file"]
        precheck_file = self._round()["selected_reply_precheck"]["result_file"]
        result = {
            "schema_version": 2,
            "phase": "final",
            "route": "rerun_feature_compare_judge",
            "task_key": "reply-review:oa_03",
            "attempt_id": "attempt_001",
            "reply_round_id": self.round_id,
            "notice_round": 3,
            "application_number": "CN2024000001A",
            "input_manifest_file": self.fixture.manifest_file,
            "input_manifest_sha256": self.fixture.manifest_sha,
            "input_hashes": self.fixture.input_hashes,
            "precheck_file": precheck_file,
            "precheck_sha256": sha(self.root / precheck_file),
            "basis_ids": ["ck-1"],
            "amendment_review_file": amendment_file,
            "amendment_review_sha256": sha(self.root / amendment_file),
            "prior_art_fulltext_files": [
                self._selected_fulltext("CN112527848A"),
                self._selected_fulltext("CN112699134A"),
            ],
            "outcome": "negative",
            "points": [{
                "point_id": 1, "basis_id": "ck-1", "challenge_status": "none",
                "used_in_prior_office_action": True, "argument_summary": "applicant point",
                "claim_basis": "explicit", "argument_merit": "unsupported",
                "outcome_impact": "none", "chain_coverage": "covered",
            }],
            "reply_plan": [{
                "point_id": 1, "basis_id": "ck-1", "disposition": "negative",
                "assessment": {
                    "kind": VALIDATOR.ASSESSMENT_KINDS["negative"],
                    "text": "The selected evidence does not overcome the objection.",
                },
                "evidence_files": [
                    *[
                        f"attempts/reply_compare_oa_03_{doc_id}/attempt_001/result.json"
                        for doc_id in ("CN112527848A", "CN112699134A")
                    ],
                ],
            }],
            "common_knowledge": {
                "used_in_prior_office_action": True,
                "evidence_status": "presumed_established",
            },
            "common_knowledge_basis_results": [{
                "basis_id": "ck-1", "used_in_prior_office_action": True,
                "challenge_status": "none", "evidence_status": "presumed_established", "evidence_files": [],
            }],
            "uses_new_prior_art": False,
            "automatic_search": False,
            "existing_evidence_rechecked": True,
            "full_review_handoff": False,
        }
        write_json(self.root / result_file, result)
        self._set_result_hash("reply-review:oa_03", result_file)

    def _add_selected_fetches(self):
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        state["documents"] = {}
        for doc_id in ("CN112527848A", "CN112699134A"):
            attempt_dir = self.root / "attempts" / f"fetch_{doc_id}_oa_03" / "attempt_001"
            fulltext = attempt_dir / "artifacts" / "fulltext.md"
            fulltext.parent.mkdir(parents=True, exist_ok=True)
            text = f"{doc_id} selected fulltext\nclaims 1-6\n" + "\n".join(claim["text"] for claim in self.fixture.claims) + "\n"
            fulltext.write_text(text, encoding="utf-8")
            result = {
                "task_key": f"fetch_{doc_id}_oa_03",
                "attempt_id": "attempt_001",
                "task_id": "CN2024000001A",
                "mode": "comparative_docs",
                "status": "success",
                "method": "existing_file",
                "file_path": str(fulltext.relative_to(self.root)),
                "char_count": len(text),
                "attempts": [{"source": "existing_file", "status": "success"}],
                "error_code": None,
                "error": None,
                "batch_id": f"fetch_{doc_id}_oa_03",
                "doc_id": doc_id,
                "source_round_id": self.round_id,
                "search_goal": "novelty_search",
                "d_result_file": None,
                "publication_date": "20200101",
                "filing_date": "20190101",
                "priority_dates": ["20190101"],
                "has_formula": False,
                "formula_count": 0,
            }
            result_path = attempt_dir / "result.json"
            write_json(result_path, result)
            state["tasks"][result["task_key"]] = {
                "agent": "fetch",
                "selected_attempt": "attempt_001",
                "attempts": [{
                    "attempt_id": "attempt_001", "status": "completed",
                    "attempt_dir": str(attempt_dir.relative_to(self.root)),
                    "output_file": str(result_path.relative_to(self.root)),
                    "result_sha256": sha(result_path),
                }],
            }
            state["documents"][doc_id] = {
                "selected_f_attempt": "attempt_001",
                "f_status": "completed",
                "f_attempts": [{
                    "attempt_id": "attempt_001",
                    "fulltext_file": str(fulltext.relative_to(self.root)),
                    "result_file": str(result_path.relative_to(self.root)),
                }],
            }

        # Keep an unrelated root-workflow Fetch selected in the same case.  A
        # reply round must derive its literature from the registered OA
        # citation table instead of consuming every selected root document.
        root_doc_id = "CN999999999A"
        attempt_dir = self.root / "attempts" / f"fetch_{root_doc_id}" / "attempt_001"
        fulltext = attempt_dir / "artifacts" / "fulltext.md"
        fulltext.parent.mkdir(parents=True, exist_ok=True)
        text = f"{root_doc_id} unrelated root fulltext\n"
        fulltext.write_text(text, encoding="utf-8")
        result_path = attempt_dir / "result.json"
        write_json(result_path, {
            "task_key": f"fetch_{root_doc_id}",
            "attempt_id": "attempt_001",
            "task_id": "CN2024000001A",
            "mode": "comparative_docs",
            "status": "success",
            "method": "existing_file",
            "file_path": str(fulltext.relative_to(self.root)),
            "char_count": len(text),
            "attempts": [{"source": "existing_file", "status": "success"}],
            "error_code": None,
            "error": None,
            "batch_id": f"fetch_{root_doc_id}",
            "doc_id": root_doc_id,
            "source_round_id": "round_001",
            "search_goal": "novelty_search",
            "d_result_file": None,
            "publication_date": "20200101",
            "filing_date": "20190101",
            "priority_dates": ["20190101"],
            "has_formula": False,
            "formula_count": 0,
        })
        state["tasks"][f"fetch_{root_doc_id}"] = {
            "agent": "fetch",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "status": "completed",
                "attempt_dir": str(attempt_dir.relative_to(self.root)),
                "output_file": str(result_path.relative_to(self.root)),
                "result_sha256": sha(result_path),
            }],
        }
        state["documents"][root_doc_id] = {
            "selected_f_attempt": "attempt_001",
            "f_status": "completed",
            "f_attempts": [{
                "attempt_id": "attempt_001",
                "fulltext_file": str(fulltext.relative_to(self.root)),
                "result_file": str(result_path.relative_to(self.root)),
            }],
        }
        write_json(self.state_path, state)

    def _feature_result(self, result_file: str) -> None:
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        round_state = state["reply_rounds"][self.round_id]
        task_info_file = round_state["oa_task_info_file"]
        task_info_hash = round_state["oa_task_info_sha256"]
        result = {
            "retrieval_contract_version": 2,
            "task_key": "reply-feature:oa_03",
            "attempt_id": "attempt_001",
            "task_info_file": task_info_file,
            "task_info_sha256": task_info_hash,
            "claims_sha256": VALIDATOR.sha256_json(self.fixture.claims),
            "atomic_features": claim_features(self.fixture.claims),
        }
        write_json(self.root / result_file, result)
        self._set_result_hash("reply-feature:oa_03", result_file)

    def _compare_result(self, result_file: str, doc_id: str, feature_file: str) -> None:
        result = {
            "task_key": f"reply-compare:oa_03:{doc_id}",
            "attempt_id": "attempt_001",
            "doc_id": doc_id,
            "basis_id": "ck-1",
            "task_info_file": self._round()["oa_task_info_file"],
            "task_info_sha256": self._round()["oa_task_info_sha256"],
            "claims_sha256": VALIDATOR.sha256_json(self.fixture.claims),
            "feature_result_file": feature_file,
            "feature_result_sha256": sha(self.root / feature_file),
            "selected_fulltext_file": self._selected_fulltext(doc_id),
            "selected_fulltext_sha256": sha(self.root / self._selected_fulltext(doc_id)),
            "feature_matrix": comparison_rows(claim_features(self.fixture.claims), full=True),
        }
        write_json(self.root / result_file, result)
        self._set_result_hash(f"reply-compare:oa_03:{doc_id}", result_file)

    def _judge_result(self, result_file: str, feature_file: str, compare_files: list[str], precheck_file: str):
        result = {
            **judge_legal_conclusions(self.fixture.claims, doc_ids=[json.loads((self.root / path).read_text())["doc_id"] for path in compare_files]),
            "task_key": "reply-judge:oa_03",
            "attempt_id": "attempt_001",
            "oa_citations_file": self._round()["oa_citations_file"],
            "oa_citations_sha256": self._round()["oa_citations_sha256"],
            "task_info_file": self._round()["oa_task_info_file"],
            "task_info_sha256": self._round()["oa_task_info_sha256"],
            "claims_sha256": VALIDATOR.sha256_json(self.fixture.claims),
            "feature_result_file": feature_file,
            "feature_result_sha256": sha(self.root / feature_file),
            "compare_result_files": compare_files,
            "compare_result_sha256s": [sha(self.root / path) for path in compare_files],
            "precheck_file": precheck_file,
            "precheck_sha256": sha(self.root / precheck_file),
            "basis_ids": ["ck-1"],
            "common_knowledge_basis_results": [{
                "basis_id": "ck-1", "used_in_prior_office_action": True,
                "challenge_status": "none", "evidence_status": "presumed_established", "evidence_files": [],
            }],
        }
        write_json(self.root / result_file, result)
        self._set_result_hash("reply-judge:oa_03", result_file)

    def _round(self):
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        return state["reply_rounds"][self.round_id]

    def _revision(self) -> int:
        return json.loads(self.state_path.read_text(encoding="utf-8"))["revision"]

    def _selected_fulltext(self, doc_id: str) -> str:
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        return state["documents"][doc_id]["f_attempts"][0]["fulltext_file"]

    def _start_recheck_feature(self):
        registered = EVIDENCE.register_citations(
            self.root, notice_round=3, expected_revision=self._revision()
        )
        amendment_context = STARTER.start_attempt(
            self.state_path, registered["revision"], "amendment-review", 3, "attempt_001"
        )
        self._amendment_candidate(amendment_context["output_file"])
        anchor = STARTER.bind_claim_anchor(
            self.state_path, self._revision(), 3, "attempt_001"
        )
        self.assertEqual(anchor["revision"], self._revision())
        self.assertEqual(
            self._run_candidate_apply("amendment-review:oa_03", self._revision()), 0
        )
        self._add_selected_fetches()
        precheck_context = STARTER.start_attempt(
            self.state_path, self._revision(), "reply-review-precheck", 3, "attempt_001"
        )
        self._precheck_candidate(precheck_context["output_file"])
        self.assertEqual(
            self._run_candidate_apply(
                "reply-review-precheck:oa_03", self._revision()
            ),
            0,
        )
        TASK_INFO.build_reply_task_info(
            self.root, notice_round=3, expected_revision=self._revision()
        )
        return STARTER.start_attempt(
            self.state_path, self._revision(), "reply-feature", 3, "attempt_001"
        )

    def test_initial_fixture_is_a_valid_selected_oa_round(self):
        self.assertEqual(WORKFLOW.validate_task_workspace(self.root), [])
        registered = EVIDENCE.register_citations(self.root, notice_round=3, expected_revision=0)
        self.assertEqual(registered["revision"], 1)
        self.assertEqual(
            [(item["label"], item["publication_number"]) for item in registered["citations"]],
            [("D1", "CN112527848A"), ("D2", "CN112699134A")],
        )

    def test_selected_oa_runs_complete_six_claim_reply_without_root_judge(self):
        registered = EVIDENCE.register_citations(self.root, notice_round=3, expected_revision=0)
        self.assertEqual(registered["revision"], 1)

        amendment_context = STARTER.start_attempt(
            self.state_path, 1, "amendment-review", 3, "attempt_001"
        )
        self._amendment_candidate(amendment_context["output_file"])
        bound = STARTER.bind_claim_anchor(self.state_path, 2, 3, "attempt_001")
        self.assertEqual(bound["revision"], 3)
        self.assertEqual(self._run_candidate_apply("amendment-review:oa_03", 3), 0)

        # The amendment/precheck stages consume selected Fetch fulltexts, while
        # the OA citation table remains the sole source of their D1/D2 IDs.
        self._add_selected_fetches()
        fetch_errors = []
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        fetches = VALIDATOR.selected_fetch_fulltexts(self.root, state, fetch_errors)
        self.assertEqual(
            set(fetches), {"CN112527848A", "CN112699134A", "CN999999999A"}, fetch_errors
        )
        round_state = state["reply_rounds"][self.round_id]
        citation_errors = []
        self.assertEqual(
            VALIDATOR.selected_reply_prior_art_doc_ids(
                self.root, state, self.round_id, round_state, citation_errors
            ),
            {"CN112527848A", "CN112699134A"},
            citation_errors,
        )
        precheck_context = STARTER.start_attempt(
            self.state_path, self._revision(), "reply-review-precheck", 3, "attempt_001"
        )
        self.assertEqual(
            set(precheck_context["evidence_doc_ids"]),
            {"CN112527848A", "CN112699134A"},
        )
        self.assertFalse(any("CN999999999A" in path for path in precheck_context["input_files"]))
        self._precheck_candidate(precheck_context["output_file"])
        self.assertEqual(
            self._run_candidate_apply("reply-review-precheck:oa_03", self._revision()), 0
        )

        task_info = TASK_INFO.build_reply_task_info(
            self.root, notice_round=3, expected_revision=self._revision()
        )
        self.assertEqual(task_info["revision"], self._revision())
        round_task_info = json.loads(
            (self.root / task_info["oa_task_info_file"]).read_text(encoding="utf-8")
        )
        self.assertEqual(
            [claim["claim_number"] for claim in round_task_info["claims"]],
            list(range(1, 7)),
        )
        self.assertEqual((self.root / "task_info.json").read_bytes(), self.root_task_info_bytes)

        feature_context = STARTER.start_attempt(
            self.state_path, self._revision(), "reply-feature", 3, "attempt_001"
        )
        self._feature_result(feature_context["output_file"])
        self.assertEqual(self._run_candidate_apply("reply-feature:oa_03", self._revision()), 0)

        compare_files = []
        for doc_id in ("CN112527848A", "CN112699134A"):
            compare_context = STARTER.start_attempt(
                self.state_path, self._revision(), "reply-compare", 3,
                "attempt_001", doc_id,
            )
            self._compare_result(
                compare_context["output_file"], doc_id,
                "attempts/reply_feature_oa_03/attempt_001/result.json",
            )
            self.assertEqual(
                self._run_candidate_apply(
                    f"reply-compare:oa_03:{doc_id}", self._revision()
                ),
                0,
            )
            compare_files.append(compare_context["output_file"])

        judge_context = STARTER.start_attempt(
            self.state_path, self._revision(), "reply-judge", 3, "attempt_001"
        )
        self._judge_result(
            judge_context["output_file"],
            "attempts/reply_feature_oa_03/attempt_001/result.json",
            compare_files,
            "attempts/reply_review_precheck_oa_03/attempt_001/result.json",
        )
        self.assertEqual(self._run_candidate_apply("reply-judge:oa_03", self._revision()), 0)

        review_context = STARTER.start_attempt(
            self.state_path, self._revision(), "reply-review", 3, "attempt_001"
        )
        self._review_candidate(review_context["output_file"])
        self.assertEqual(self._run_candidate_apply("reply-review:oa_03", self._revision()), 0)

        reply_context = STARTER.start_attempt(
            self.state_path, self._revision(), "reply", 3, "attempt_001"
        )
        markdown = self.fixture.markdown("negative")
        write_json_path = self.root / reply_context["output_file"]
        write_json_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_path.write_text(markdown, encoding="utf-8")
        delivery = self.root / reply_context["delivery_file"]
        delivery.parent.mkdir(parents=True, exist_ok=True)
        delivery.write_text(markdown, encoding="utf-8")
        self._set_result_hash("reply:oa_03", reply_context["output_file"])
        self.assertEqual(self._run_candidate_apply("reply:oa_03", self._revision()), 0)

        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        round_state = state["reply_rounds"][self.round_id]
        self.assertEqual(round_state["status"], "completed")
        self.assertEqual(
            round_state["selected_evidence_recheck"]["existing_doc_ids"],
            ["CN112527848A", "CN112699134A"],
        )
        self.assertNotIn("judge", state["tasks"])
        self.assertEqual(
            VALIDATOR.selected_reply_prior_art_doc_ids(
                self.root, state, self.round_id, round_state, []
            ),
            {"CN112527848A", "CN112699134A"},
        )
        errors = []
        VALIDATOR.validate_reply_rounds(self.root, state, errors)
        self.assertEqual(errors, [])
        self.assertEqual(WORKFLOW.validate_task_workspace(self.root), [])

    def test_reply_feature_interrupt_resume_reuses_existing_output_before_gate(self):
        feature_context = self._start_recheck_feature()
        runtime_id = "reply-feature-runtime"
        UPDATER.bind_runtime_task(
            self.state_path,
            self._revision(),
            feature_context["task_key"],
            feature_context["attempt_id"],
            runtime_id,
        )
        before_interrupt = json.loads(self.state_path.read_text(encoding="utf-8"))
        original_marker = before_interrupt["running_tasks"][0]
        UPDATER.terminalize_runtime_task(
            self.state_path,
            self._revision(),
            feature_context["task_key"],
            feature_context["attempt_id"],
            runtime_id,
            1,
            "interrupted",
        )

        # The worker installed its official result after the runtime stopped.
        # Recovery may hand it to the existing candidate gate, but it must not
        # select it while reactivating the exact attempt.
        self._feature_result(feature_context["output_file"])
        checkpoint = RECOVERY.recovery_decision(self.root, trigger="continue")
        self.assertEqual(checkpoint["decision"], "resume_interrupted")
        candidate = checkpoint["recovery_candidates"][0]
        self.assertEqual(candidate["action"], "reuse_existing_output")

        UPDATER.resume_interrupted_attempt(
            self.state_path,
            self._revision(),
            feature_context["task_key"],
            feature_context["attempt_id"],
            runtime_id,
            1,
        )
        resumed = json.loads(self.state_path.read_text(encoding="utf-8"))
        resumed_task = resumed["tasks"][feature_context["task_key"]]
        self.assertIsNone(resumed_task.get("selected_attempt"))
        self.assertEqual(resumed["running_tasks"], [original_marker])
        self.assertNotIn(
            UPDATER.RECOVERY_MARKER_FIELD, resumed_task["attempts"][0]
        )

        self.assertEqual(
            self._run_candidate_apply(
                feature_context["task_key"], self._revision()
            ),
            0,
        )
        final_state = json.loads(self.state_path.read_text(encoding="utf-8"))
        final_task = final_state["tasks"][feature_context["task_key"]]
        self.assertEqual(final_task["status"], "completed")
        self.assertEqual(final_task["selected_attempt"], "attempt_001")

    def test_reply_feature_preflight_repair_count_survives_interrupt_resume(self):
        feature_context = self._start_recheck_feature()
        runtime_id = "reply-feature-repair-runtime"
        UPDATER.bind_runtime_task(
            self.state_path,
            self._revision(),
            feature_context["task_key"],
            feature_context["attempt_id"],
            runtime_id,
        )

        previous_workspace = AGENT_RESULT.REPLY_START.WORKSPACE
        AGENT_RESULT.REPLY_START.WORKSPACE = self.root.parent.resolve()
        try:
            initialized = AGENT_RESULT._init(
                self.root, feature_context["task_key"], feature_context["attempt_id"]
            )
            self.assertEqual(initialized["status"], "initialized")
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            attempt = state["tasks"][feature_context["task_key"]]["attempts"][0]
            attempt_dir = self.root / attempt["attempt_dir"]
            draft = attempt_dir / "result.preflight.json"
            tracking = attempt_dir / "result.preflight.state.json"

            draft.write_text('{"broken": 1}\n', encoding="utf-8")
            first = AGENT_RESULT._publish(
                self.root, feature_context["task_key"], feature_context["attempt_id"]
            )
            self.assertEqual(first["status"], "repair_required")
            first_tracking = json.loads(tracking.read_text(encoding="utf-8"))
            self.assertEqual(first_tracking["repair_count"], 0)
            self.assertEqual(len(first_tracking["seen_hashes"]), 1)

            draft.write_text('{"broken": 2}\n', encoding="utf-8")
            before_draft = draft.read_bytes()
            before_tracking = tracking.read_bytes()
            UPDATER.terminalize_runtime_task(
                self.state_path,
                self._revision(),
                feature_context["task_key"],
                feature_context["attempt_id"],
                runtime_id,
                1,
                "interrupted",
            )
            checkpoint = RECOVERY.recovery_decision(self.root, trigger="continue")
            candidate = checkpoint["recovery_candidates"][0]
            self.assertEqual(candidate["action"], "resume_same_attempt")
            self.assertEqual(candidate["repair_count"], 0)
            UPDATER.resume_interrupted_attempt(
                self.state_path,
                self._revision(),
                feature_context["task_key"],
                feature_context["attempt_id"],
                runtime_id,
                1,
            )
            self.assertEqual(draft.read_bytes(), before_draft)
            self.assertEqual(tracking.read_bytes(), before_tracking)

            second = AGENT_RESULT._publish(
                self.root, feature_context["task_key"], feature_context["attempt_id"]
            )
            self.assertEqual(second["status"], "repair_required")
            second_tracking = json.loads(tracking.read_text(encoding="utf-8"))
            self.assertEqual(second_tracking["repair_count"], 1)
            self.assertEqual(len(second_tracking["seen_hashes"]), 2)
        finally:
            AGENT_RESULT.REPLY_START.WORKSPACE = previous_workspace

    def test_root_judge_adopts_three_of_eight_compare_inputs_for_main_and_reply(self):
        top = TOP_LEVEL.CFTopLevelContractTest("runTest")
        top.setUp()
        try:
            root = top.make_workspace(
                [
                    (f"D{number}", ["full", "missing"] if number == 1 else
                     (["missing", "full"] if number == 2 else ["full", "full"]))
                    for number in range(1, 9)
                ]
            )
            state_path = root / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            judge_path = root / "attempts/judge/attempt_001/result.json"
            judge = json.loads(judge_path.read_text(encoding="utf-8"))
            compare_files = judge["compare_result_files"]
            judge.update({
                "claims_allowable": False,
                "rejection_type": "inventive_step",
                "closest_prior_art_id": "D1",
                "secondary_prior_art_ids": ["D2", "D3"],
                "missing_features": [],
                "claim_results": [{
                    "claim_number": 1,
                    "claims_allowable": False,
                    "rejection_type": "inventive_step",
                    "missing_features": [],
                    "compare_doc_ids": ["D1", "D2", "D3"],
                    "combination_analysis": {
                        "d1_doc_id": "D1",
                        "secondary_doc_ids": ["D2", "D3"],
                        "d1_missing_features": ["F2"],
                        "secondary_feature_coverage": [
                            {"doc_id": "D2", "feature_ids": ["F2"]},
                            {"doc_id": "D3", "feature_ids": ["F1", "F2"]},
                        ],
                        "motivation_hint": {
                            "evidence": [{"source_id": "D1", "location": "D1: selected claim"}],
                            "conclusion": "The selected disclosures provide a reason to combine the teachings.",
                        },
                    },
                }],
            })
            write_json(judge_path, judge)
            # The production validator binds every selected root result to its
            # immutable attempt hash/snapshot; the fixture writer predates that
            # field, so bind the generated files here without weakening checks.
            for task in state["tasks"].values():
                if not isinstance(task, dict) or task.get("agent") not in {"feature", "compare", "judge"}:
                    continue
                attempt = task["attempts"][0]
                output = root / attempt["output_file"]
                attempt["result_sha256"] = sha(output)
            state["tasks"]["judge"]["attempts"][0]["result_sha256"] = sha(judge_path)
            ensure_selection_snapshots(root, state, VALIDATOR.SECURITY, include_root=True)
            write_json(state_path, state)

            # Main gate: all eight Compare inputs remain in the Judge trace,
            # while only three are adopted by its derived claim conclusion.
            self.assertEqual(WORKFLOW.validate_task_workspace(root), [])
            errors = []
            selected = VALIDATOR.selected_root_judge_doc_ids(root, state, errors)
            self.assertEqual(selected, ["D1", "D2", "D3"], errors)
            self.assertEqual(errors, [])
            self.assertEqual(len(compare_files), 8)
            self.assertEqual(
                judge["claim_results"][0]["compare_doc_ids"], ["D1", "D2", "D3"]
            )
        finally:
            top.tearDown()
