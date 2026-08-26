from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT / "workspace"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PREP = load_module("test_proactive_prepare", ROOT / "scripts/prepare_proactive_amendment_inputs.py")
VALIDATOR = load_module("test_proactive_validator", ROOT / "scripts/validate_proactive_amendment.py")
BUILDER = load_module("test_proactive_builder", ROOT / "scripts/build_task_info.py")
FETCH = load_module("test_proactive_fetch_validator", ROOT / ".agents/skills/fetch-document/scripts/validate_fetch_result.py")
WORKFLOW = load_module("test_proactive_workflow_validator", ROOT / "scripts/validate_workflow_contract.py")


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ProactiveAmendmentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.case = Path(tempfile.mkdtemp(prefix="proactive-test-", dir=WORKSPACE))
        write_json(self.case / "workflow_state.json", {"contract_version": 4, "revision": 0, "tasks": {}, "running_tasks": []})
        self.public = self.case / "public.pdf"
        self.public.write_bytes(b"%PDF-1.7\npublic text")
        self.claims = self.case / "claims.md"
        self.claims.write_text("# Claims\n1. 一种装置，包括修改模块。\n", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.case, ignore_errors=True)

    def _prepare_pair(self, *, application_number: str | None = "APP-12") -> dict:
        return PREP.prepare_inputs(
            self.case,
            application_number,
            "CN123456789012A",
            {"public_text": self.public, "amended_claims": self.claims},
        )

    def _active_workspace(self) -> tuple[dict, dict, dict, dict]:
        prepared = self._prepare_pair(application_number="1234567890123")
        _manifest, entries, errors = VALIDATOR.validate_manifest(
            self.case,
            prepared["manifest_file"],
            manifest_sha256=prepared["manifest_sha256"],
            expected_application_number="1234567890123",
            expected_publication_number="CN123456789012A",
        )
        self.assertEqual(errors, [])

        target_dir = self.case / "attempts" / "fetch_target" / "attempt_001"
        target_dir.mkdir(parents=True)
        target_fulltext = target_dir / "fulltext.md"
        target_text = "## Claims\n1. 一种原始装置，包括原始模块。\n\n## Description\n公开文本说明书。\n"
        target_fulltext.write_text(target_text, encoding="utf-8")
        target_result = {
            "task_key": "target_patent",
            "attempt_id": "attempt_001",
            "task_id": "CN123456789012A",
            "mode": "target_patent",
            "status": "success",
            "method": "public_pdf",
            "file_path": str(target_fulltext.relative_to(self.case)),
            "char_count": len(target_text),
            "attempts": [{
                "source": "local_public_pdf",
                "status": "success",
                "source_copy_path": entries["public_text"]["copy_path"],
                "source_copy_sha256": entries["public_text"]["copy_sha256"],
                "observed_publication_number": "CN123456789012A",
                "application_identity_status": "passed",
                "observed_application_number": "1234567890123",
                "expected_title": "Synthetic target",
                "observed_title": "Synthetic target",
            }],
            "error_code": None,
            "error": None,
            "batch_id": "target_patent",
            "doc_id": "CN123456789012A",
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
                "section_boundary": "heading",
            },
            "has_formula": False,
            "formula_count": 0,
            "requested_application_number": "1234567890123",
            "resolved_publication_number": "CN123456789012A",
            "observed_application_number": "1234567890123",
            "application_identity_status": "passed",
        }
        target_result_path = target_dir / "result.json"
        write_json(target_result_path, target_result)

        amended_dir = self.case / "attempts" / "proactive_amended_claims" / "attempt_001"
        amended_dir.mkdir(parents=True)
        amended_fulltext = amended_dir / "normalized.md"
        amended_text = "## Claims\n1. 一种修改后的装置，包括新增模块。\n2. 根据权利要求1所述的装置，其中新增模块执行校验。\n"
        amended_fulltext.write_text(amended_text, encoding="utf-8")
        amended_result = {
            "task_key": "proactive_amended_claims",
            "attempt_id": "attempt_001",
            "task_id": "CN123456789012A",
            "mode": "proactive_amended_claims",
            "status": "success",
            "method": "local_text",
            "file_path": str(amended_fulltext.relative_to(self.case)),
            "char_count": len(amended_text),
            "attempts": [{"source": "local_text", "status": "success"}],
            "error_code": None,
            "error": None,
            "source_copy_path": entries["amended_claims"]["copy_path"],
            "source_copy_sha256": entries["amended_claims"]["copy_sha256"],
            "claims_count": 2,
            "claims_section": {
                "status": "complete",
                "source": "selected_amended_claims",
                "claim_count": 2,
                "claim_numbers": [1, 2],
                "section_boundary": "eof",
            },
        }
        amended_result_path = amended_dir / "result.json"
        write_json(amended_result_path, amended_result)

        state = {
            "contract_version": 5,
            "revision": 0,
            "search_source_priority": {"status": "resolved", "preferred": "patent", "fallback": "paper", "basis": "test"},
            "search_gap_exists": False,
            "search_gap_source_files": [],
            "gap_source_routes": {},
            "search_loops": {"novelty_search": {"status": "not_started"}, "gap_search": {"status": "not_started"}, "common_knowledge_evidence": {"status": "not_started"}},
            "paper_search_loops": {"novelty_search": {"status": "not_started"}, "gap_search": {"status": "not_started"}},
            "review_basis": {
                "mode": "proactive_amendment",
                "application_number": "1234567890123",
                "publication_number": "CN123456789012A",
                "input_manifest_file": prepared["manifest_file"],
                "input_manifest_sha256": prepared["manifest_sha256"],
                "public_text": {"path": entries["public_text"]["copy_path"], "sha256": entries["public_text"]["copy_sha256"]},
                "amended_claims": {"path": entries["amended_claims"]["copy_path"], "sha256": entries["amended_claims"]["copy_sha256"]},
                "article_33": {"status": "not_reviewed"},
                "selected_amended_claims": {
                    "task_key": "proactive_amended_claims",
                    "selected_attempt": "attempt_001",
                    "result_file": str(amended_result_path.relative_to(self.case)),
                    "result_sha256": sha256(amended_result_path),
                    "fulltext_file": str(amended_fulltext.relative_to(self.case)),
                    "fulltext_sha256": sha256(amended_fulltext),
                },
            },
            "target_patent": {
                "task_key": "target_patent",
                "selected_f_attempt": "attempt_001",
                "selected_result_file": str(target_result_path.relative_to(self.case)),
                "selected_fulltext_file": str(target_fulltext.relative_to(self.case)),
            },
            "tasks": {
                "target_patent": {
                    "agent": "fetch",
                    "status": "completed",
                    "selected_attempt": "attempt_001",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "completed",
                        "attempt_dir": str(target_dir.relative_to(self.case)),
                        "output_file": str(target_result_path.relative_to(self.case)),
                        "input_files": [entries["public_text"]["copy_path"]],
                        "artifact_files": [str(target_fulltext.relative_to(self.case))],
                    }],
                },
                "proactive_amended_claims": {
                    "agent": "fetch",
                    "mode": "proactive_amended_claims",
                    "status": "completed",
                    "selected_attempt": "attempt_001",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "completed",
                        "attempt_dir": str(amended_dir.relative_to(self.case)),
                        "output_file": str(amended_result_path.relative_to(self.case)),
                        "input_files": [entries["amended_claims"]["copy_path"]],
                        "artifact_files": [str(amended_fulltext.relative_to(self.case))],
                        "result_sha256": sha256(amended_result_path),
                    }],
                },
            },
            "running_tasks": [],
        }
        write_json(self.case / "workflow_state.json", state)
        return state, target_result, amended_result, entries

    def test_pair_manifest_is_content_addressed_and_hashes_both_inputs(self) -> None:
        prepared = self._prepare_pair()
        self.assertRegex(prepared["manifest_file"], r"^proactive_amendments/input_manifests/[0-9a-f]{64}\.json$")
        _manifest, entries, errors = VALIDATOR.validate_manifest(self.case, prepared["manifest_file"], manifest_sha256=prepared["manifest_sha256"], expected_application_number="APP12", expected_publication_number="CN123456789012A")
        self.assertEqual(errors, [])
        self.assertEqual(set(entries), {"public_text", "amended_claims"})
        self.assertEqual(entries["public_text"]["copy_sha256"], sha256(self.case / entries["public_text"]["copy_path"]))
        self.assertEqual(entries["amended_claims"]["copy_sha256"], sha256(self.case / entries["amended_claims"]["copy_path"]))
        _manifest, _entries, mismatch = VALIDATOR.validate_manifest(self.case, prepared["manifest_file"], manifest_sha256=prepared["manifest_sha256"], expected_publication_number="CN000000000001A")
        self.assertTrue(any("publication_number" in error for error in mismatch))

    def test_manifest_rejects_bad_pdf_and_hash(self) -> None:
        bad_pdf = self.case / "bad.pdf"
        bad_pdf.write_bytes(b"not a pdf")
        with self.assertRaises(PREP.InputError):
            PREP.prepare_inputs(self.case, None, "CN123456789012A", {"public_text": bad_pdf, "amended_claims": self.claims})
        plain_public = self.case / "public.txt"
        plain_public.write_text("公开文本", encoding="utf-8")
        with self.assertRaisesRegex(PREP.InputError, "public_text must be a PDF"):
            PREP.prepare_inputs(self.case, None, "CN123456789012A", {"public_text": plain_public, "amended_claims": self.claims})
        prepared = self._prepare_pair(application_number=None)
        manifest_path = self.case / prepared["manifest_file"]
        manifest_path.write_text(manifest_path.read_text(encoding="utf-8") + " ", encoding="utf-8")
        _manifest, _entries, errors = VALIDATOR.validate_manifest(self.case, prepared["manifest_file"], manifest_sha256=prepared["manifest_sha256"])
        self.assertTrue(any("hash mismatch" in error for error in errors))

        manifest = json.loads((self.case / prepared["manifest_file"]).read_text(encoding="utf-8"))
        plain_bytes = "公开文本".encode("utf-8")
        plain_hash = hashlib.sha256(plain_bytes).hexdigest()
        plain_rel = f"proactive_amendments/inputs/public_text/{plain_hash}.txt"
        plain_path = self.case / plain_rel
        plain_path.parent.mkdir(parents=True, exist_ok=True)
        plain_path.write_bytes(plain_bytes)
        for entry in manifest["inputs"]:
            if entry["role"] == "public_text":
                entry.update(copy_path=plain_rel, copy_sha256=plain_hash, media_type="text/plain")
        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
        manifest_rel = f"proactive_amendments/input_manifests/{manifest_hash}.json"
        manifest_path = self.case / manifest_rel
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_bytes(manifest_bytes)
        _manifest, _entries, errors = VALIDATOR.validate_manifest(self.case, manifest_rel, manifest_sha256=manifest_hash)
        self.assertTrue(any("public_text copy must be a PDF" in error for error in errors))
        amended_entry = next(entry for entry in manifest["inputs"] if entry["role"] == "amended_claims")
        with self.assertRaisesRegex(ValueError, "public_text copy must be a PDF"):
            BUILDER._proactive_manifest_sources(
                self.case,
                {
                    "mode": "proactive_amendment",
                    "application_number": manifest["application_number"],
                    "publication_number": manifest["publication_number"],
                    "input_manifest_file": manifest_rel,
                    "input_manifest_sha256": manifest_hash,
                    "public_text": {"path": plain_rel, "sha256": plain_hash},
                    "amended_claims": {"path": amended_entry["copy_path"], "sha256": amended_entry["copy_sha256"]},
                },
            )

    def test_public_text_must_bind_selected_target_fetch_input(self) -> None:
        prepared = self._prepare_pair(application_number=None)
        _manifest, entries, errors = VALIDATOR.validate_manifest(self.case, prepared["manifest_file"], manifest_sha256=prepared["manifest_sha256"])
        self.assertEqual(errors, [])
        state = {"target_patent": {"task_key": "target_patent", "selected_f_attempt": "attempt_001"}, "tasks": {"target_patent": {"status": "completed", "selected_attempt": "attempt_001", "attempts": [{"attempt_id": "attempt_001", "status": "completed", "output_file": "attempts/fetch_target/attempt_001/result.json", "input_files": []}]}}}
        target_result = {"method": "public_pdf", "attempts": [{"source": "local_public_pdf", "status": "success", "source_copy_path": "proactive_amendments/inputs/public_text/" + "0" * 64 + ".pdf", "source_copy_sha256": "0" * 64}]}
        with self.assertRaisesRegex(ValueError, "not bound"):
            BUILDER._assert_proactive_public_binding(self.case, state, target_result, entries["public_text"])

    def test_public_target_attempt_rejects_extra_input(self) -> None:
        state, target_result, _amended_result, entries = self._active_workspace()
        state["tasks"]["target_patent"]["attempts"][0]["input_files"].append("unexpected.md")
        with self.assertRaisesRegex(ValueError, "exactly once"):
            BUILDER._assert_proactive_public_binding(self.case, state, target_result, entries["public_text"])

    def test_composite_task_info_uses_amended_claims_only(self) -> None:
        state, target_result, amended_result, entries = self._active_workspace()
        self.assertEqual(VALIDATOR.validate_state(self.case, state, require_selected_claims=True), [])
        self.assertEqual(FETCH.validate_result(amended_result, "proactive_amended_claims", "proactive_amended_claims", "attempt_001", amended_result["file_path"], self.case, self.case / "attempts/proactive_amended_claims/attempt_001/result.json"), [])
        payload = BUILDER.build_task_info(self.case)
        self.assertEqual([claim["claim_number"] for claim in payload["claims"]], [1, 2])
        self.assertIn("新增模块", payload["claims"][0]["text"])
        self.assertNotIn("原始模块", json.dumps(payload["claims"], ensure_ascii=False))
        self.assertEqual(payload["claims_source"]["basis"], "selected_amended_claims")
        self.assertEqual(payload["claims_source"]["source_type"], "amended_claims")
        self.assertEqual(payload["description_source"]["basis"], "selected_public_text")
        self.assertEqual(payload["review_basis"]["article_33"], {"status": "not_reviewed"})
        self.assertEqual(BUILDER.validate_task_info(payload), [])

    def test_ordinary_build_task_info_still_uses_target_claims(self) -> None:
        state, _target_result, _amended_result, _entries = self._active_workspace()
        state.pop("review_basis")
        state["tasks"].pop("proactive_amended_claims")
        write_json(self.case / "workflow_state.json", state)
        payload = BUILDER.build_task_info(self.case)
        self.assertEqual(len(payload["claims"]), 1)
        self.assertIn("原始模块", payload["claims"][0]["text"])
        self.assertNotIn("description_source", payload)
        self.assertNotIn("review_basis", payload)

    def test_main_chain_requires_selected_proceed_pre_review(self) -> None:
        state, _target_result, _amended_result, _entries = self._active_workspace()
        state["tasks"]["feature"] = {"agent": "feature", "attempts": [{"attempt_id": "attempt_001"}]}
        errors: list[str] = []
        WORKFLOW.validate_proactive_review_gate(self.case, state, state["tasks"], errors)
        self.assertTrue(any("pre-review is required" in error for error in errors))
        state["tasks"].pop("feature")
        state["tasks"]["report"] = {"agent": "report", "attempts": [{"attempt_id": "attempt_001"}]}
        errors = []
        WORKFLOW.validate_proactive_review_gate(self.case, state, state["tasks"], errors)
        self.assertTrue(any("report requires selected pre-review" in error for error in errors))
        blocked = self.case / "blocked-review.json"
        write_json(blocked, {"gate": {"status": "blocked_input"}})
        state["review_basis"]["selected_amendment_review"] = {"result_file": str(blocked.relative_to(self.case))}
        state["tasks"]["feature"] = {"agent": "feature", "attempts": [{"attempt_id": "attempt_001"}]}
        errors = []
        WORKFLOW.validate_proactive_review_gate(self.case, state, state["tasks"], errors)
        self.assertTrue(any("gate must be proceed" in error for error in errors))

    def test_pre_review_requires_exact_article_33_and_blocks_bad_input(self) -> None:
        state, _target_result, _amended_result, _entries = self._active_workspace()
        task_info = BUILDER.build_task_info(self.case)
        claims_path = task_info["claims_source"]["path"]
        description_path = task_info["description_source"]["path"]
        result = {
            "schema_version": 1,
            "mode": "proactive_amendment",
            "task_key": "amendment-review:proactive",
            "attempt_id": "attempt_001",
            "claims_source": {"path": claims_path, "sha256": task_info["claims_source"]["sha256"]},
            "description_source": {"path": description_path, "sha256": task_info["description_source"]["sha256"]},
            "input_checks": {
                "identity": {"status": "passed", "reasons": ["matched"]},
                "completeness": {"status": "passed", "reasons": ["complete"]},
                "scope_determinacy": {"status": "blocked", "reasons": ["范围不能确定"]},
            },
            "clarity_support": {
                "clarity": {"outcome": "minor_issue", "reasons": ["term"], "affected_claim_numbers": [1]},
                "support": {"outcome": "serious_issue", "reasons": ["basis"], "affected_claim_numbers": [1]},
                "outcome": "serious_issue",
                "basis_files": [claims_path, description_path],
            },
            "article_33": {"status": "not_reviewed"},
            "gate": {"status": "blocked_input", "reason": "范围不能确定"},
        }
        self.assertEqual(VALIDATOR.validate_review_result(self.case, result, task_key="amendment-review:proactive", attempt_id="attempt_001", claims_path=claims_path, claims_sha256=task_info["claims_source"]["sha256"], description_path=description_path, description_sha256=task_info["description_source"]["sha256"]), [])
        review_errors: list[str] = []
        WORKFLOW.validate_proactive_review_attempt(self.case, self.case / "review.json", "amendment-review:proactive", "attempt_001", {"input_files": [claims_path, description_path, "unexpected.md"]}, result, task_info, review_errors)
        self.assertTrue(any("exactly claims and description" in error for error in review_errors))
        missing_basis = json.loads(json.dumps(result))
        missing_basis["clarity_support"]["basis_files"] = [claims_path]
        self.assertTrue(any("exactly cover" in error for error in VALIDATOR.validate_review_result(self.case, missing_basis)))
        forbidden_support = json.loads(json.dumps(result))
        forbidden_support["clarity_support"]["support"]["reasons"] = ["概括未超出说明书公开范围"]
        self.assertTrue(any("Article 33 scope conclusion" in error for error in VALIDATOR.validate_review_result(self.case, forbidden_support)))
        serious_proceed = json.loads(json.dumps(result))
        for finding in serious_proceed["input_checks"].values():
            finding["status"] = "passed"
        serious_proceed["gate"] = {"status": "proceed", "reason": "ready"}
        self.assertTrue(any("serious_issue" in error and "gate" in error for error in VALIDATOR.validate_review_result(self.case, serious_proceed)))
        result["article_33"] = {"status": "reviewed", "outcome": "clear"}
        self.assertTrue(any("article_33" in error for error in VALIDATOR.validate_review_result(self.case, result)))

    def test_proactive_review_prompt_prohibits_article_33_support_language(self) -> None:
        prompt = (ROOT / ".codex/agents/amendment-review.toml").read_text(encoding="utf-8")
        active = prompt.split("## 主动补正一期（proactive_amendment）", 1)[1]
        self.assertIn("只回答当前权利要求是否有说明书依据、是否得到说明书支持", active)
        self.assertIn("不得在支持性结论或理由中使用", active)
        for phrase in ("超出/未超出原说明书", "超出/未超出权利要求范围", "新增内容"):
            self.assertIn(phrase, active)

    def test_superseded_review_keeps_immutable_old_wording(self) -> None:
        state, _target_result, _amended_result, _entries = self._active_workspace()
        task_info = BUILDER.build_task_info(self.case)
        claims_path = task_info["claims_source"]["path"]
        description_path = task_info["description_source"]["path"]
        result = {
            "schema_version": 1,
            "mode": "proactive_amendment",
            "task_key": "amendment-review:proactive",
            "attempt_id": "attempt_001",
            "claims_source": {"path": claims_path, "sha256": task_info["claims_source"]["sha256"]},
            "description_source": {"path": description_path, "sha256": task_info["description_source"]["sha256"]},
            "input_checks": {
                "identity": {"status": "passed", "reasons": ["matched"]},
                "completeness": {"status": "passed", "reasons": ["complete"]},
                "scope_determinacy": {"status": "passed", "reasons": ["determinate"]},
            },
            "clarity_support": {
                "clarity": {"outcome": "clear", "reasons": ["clear"], "affected_claim_numbers": []},
                "support": {"outcome": "clear", "reasons": ["概括未超出说明书公开范围"], "affected_claim_numbers": []},
                "outcome": "clear",
                "basis_files": [claims_path, description_path],
            },
            "article_33": {"status": "not_reviewed"},
            "gate": {"status": "proceed", "reason": "ready"},
        }
        old_errors: list[str] = []
        WORKFLOW.validate_proactive_review_attempt(
            self.case,
            self.case / "review.json",
            "amendment-review:proactive",
            "attempt_001",
            {"status": "superseded", "input_files": [claims_path, description_path]},
            result,
            task_info,
            old_errors,
        )
        self.assertFalse(any("Article 33 scope conclusion" in error for error in old_errors))
        current_errors: list[str] = []
        WORKFLOW.validate_proactive_review_attempt(
            self.case,
            self.case / "review.json",
            "amendment-review:proactive",
            "attempt_001",
            {"status": "completed", "input_files": [claims_path, description_path]},
            result,
            task_info,
            current_errors,
        )
        self.assertTrue(any("Article 33 scope conclusion" in error for error in current_errors))

    def test_report_manifest_discloses_bases_pre_review_and_article_33(self) -> None:
        state, _target_result, _amended_result, _entries = self._active_workspace()
        task_info = BUILDER.build_task_info(self.case)
        claims_path = task_info["claims_source"]["path"]
        description_path = task_info["description_source"]["path"]
        claims_sha = task_info["claims_source"]["sha256"]
        description_sha = task_info["description_source"]["sha256"]
        review_path = self.case / "attempts" / "amendment_review_proactive" / "attempt_001" / "result.json"
        review = {
            "schema_version": 1,
            "mode": "proactive_amendment",
            "task_key": "amendment-review:proactive",
            "attempt_id": "attempt_001",
            "claims_source": {"path": claims_path, "sha256": claims_sha},
            "description_source": {"path": description_path, "sha256": description_sha},
            "input_checks": {"identity": {"status": "passed", "reasons": ["matched"]}, "completeness": {"status": "passed", "reasons": ["complete"]}, "scope_determinacy": {"status": "passed", "reasons": ["determinate"]}},
            "clarity_support": {"clarity": {"outcome": "clear", "reasons": ["clear"], "affected_claim_numbers": []}, "support": {"outcome": "clear", "reasons": ["supported"], "affected_claim_numbers": []}, "outcome": "clear", "basis_files": [claims_path, description_path]},
            "article_33": {"status": "not_reviewed"},
            "gate": {"status": "proceed", "reason": "ready"},
        }
        write_json(review_path, review)
        result_sha = sha256(review_path)
        pre_review = {"task_key": review["task_key"], "attempt_id": review["attempt_id"], "result_file": str(review_path.relative_to(self.case)), "result_sha256": result_sha, "claims_source": review["claims_source"], "description_source": review["description_source"], "input_checks": review["input_checks"], "clarity_support": review["clarity_support"], "article_33": review["article_33"], "gate": review["gate"]}
        report = {"review_basis": {"mode": "proactive_amendment"}, "claims_basis": {"path": claims_path, "sha256": claims_sha}, "description_basis": {"path": description_path, "sha256": description_sha}, "pre_review": pre_review, "article_33": {"status": "not_reviewed"}}
        self.assertEqual(VALIDATOR.validate_report_manifest(self.case, report, claims_path=claims_path, claims_sha256=claims_sha, description_path=description_path, description_sha256=description_sha), [])
        report["article_33"] = {"status": "reviewed"}
        self.assertTrue(any("article_33" in error for error in VALIDATOR.validate_report_manifest(self.case, report, claims_path=claims_path, claims_sha256=claims_sha, description_path=description_path, description_sha256=description_sha)))
        pointer = {"task_key": "amendment-review:proactive", "selected_attempt": "attempt_001", "result_file": str(review_path.relative_to(self.case)), "result_sha256": result_sha, "claims_source": review["claims_source"], "description_source": review["description_source"], "article_33": review["article_33"]}
        state["review_basis"]["selected_amendment_review"] = pointer
        state["tasks"]["amendment-review:proactive"] = {"agent": "amendment-review", "mode": "proactive_amendment", "status": "completed", "selected_attempt": "attempt_001", "attempts": [{"attempt_id": "attempt_001", "status": "completed", "attempt_dir": "attempts/amendment_review_proactive/attempt_001", "output_file": pointer["result_file"], "result_sha256": result_sha, "input_files": [claims_path, description_path], "artifact_files": []}]}
        self.assertEqual(VALIDATOR.validate_state(self.case, state, require_selected_claims=True), [])
        state["tasks"]["amendment-review:proactive"]["attempts"][0]["attempt_dir"] = "attempts/amendment_review_proactive/attempt_002"
        self.assertTrue(any("attempt_dir" in error for error in VALIDATOR.validate_state(self.case, state, require_selected_claims=True)))
        state["tasks"]["amendment-review:proactive"]["attempts"][0]["attempt_dir"] = "attempts/amendment_review_proactive/attempt_001"
        state["tasks"]["amendment-review:proactive"]["attempts"][0]["result_sha256"] = "0" * 64
        self.assertTrue(any("result_sha256" in error for error in VALIDATOR.validate_state(self.case, state, require_selected_claims=True)))


if __name__ == "__main__":
    unittest.main()
