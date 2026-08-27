import importlib.util
import hashlib
import json
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_task_info.py"
SPEC = importlib.util.spec_from_file_location("build_task_info", SCRIPT)
BUILDER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(BUILDER)


class BuildTaskInfoTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)

    def tearDown(self):
        self.tempdir.cleanup()

    def make_target(self, text):
        attempt = self.root / "attempts" / "fetch_target" / "attempt_001"
        attempt.mkdir(parents=True)
        fulltext = attempt / "fulltext.md"
        fulltext.write_text(text, encoding="utf-8")
        result = {
            "task_key": "fetch:target",
            "attempt_id": "attempt_001",
            "task_id": "CN123A",
            "mode": "target_patent",
            "status": "success",
            "file_path": "attempts/fetch_target/attempt_001/fulltext.md",
            "char_count": len(text),
            "doc_id": "CN123A",
            "patent_title": "Test patent",
            "filing_date": "20220102",
            "publication_date": "20230102",
            "priority_dates": ["20220101"],
            "claims_count": 3 if "技术领域" in text else 2,
            "claims_section": {
                "status": "complete",
                "source": "selected_fulltext",
                "claim_count": 3 if "技术领域" in text else 2,
                "claim_numbers": list(range(1, 4 if "技术领域" in text else 3)),
                "section_boundary": "heading" if "技术领域" in text else "eof",
            },
        }
        (attempt / "result.json").write_text(json.dumps(result), encoding="utf-8")
        (self.root / "workflow_state.json").write_text(json.dumps({
            "revision": 0,
            "target_patent": {
                "selected_f_attempt": "attempt_001",
                "selected_result_file": "attempts/fetch_target/attempt_001/result.json",
                "selected_fulltext_file": "attempts/fetch_target/attempt_001/fulltext.md",
            }
        }), encoding="utf-8")

    def make_proactive_migration_case(self, *, feature_status="superseded", selected_feature=None):
        """Create an old 42-claim task_info plus a validated 30-claim basis."""
        target_dir = self.root / "attempts" / "target_patent" / "attempt_001"
        target_dir.mkdir(parents=True)
        target_text = "## Claims\n" + "\n".join(
            f"{number}. 一种原始装置，包括模块{number}。"
            for number in range(1, 43)
        ) + "\n\n## Description\n公开文本说明书。\n"
        target_fulltext = target_dir / "fulltext.md"
        target_fulltext.write_text(target_text, encoding="utf-8")

        public_pdf = self.root / "proactive_amendments" / "inputs" / "public_text" / "public.pdf"
        public_pdf.parent.mkdir(parents=True)
        public_pdf.write_bytes(b"%PDF-1.7\npublic publication")
        amended_pdf = self.root / "proactive_amendments" / "inputs" / "amended_claims" / "amended.pdf"
        amended_pdf.parent.mkdir(parents=True)
        amended_pdf.write_bytes(b"%PDF-1.7\namended claims")
        public_sha = hashlib.sha256(public_pdf.read_bytes()).hexdigest()
        amended_sha = hashlib.sha256(amended_pdf.read_bytes()).hexdigest()
        public_copy = public_pdf.with_name(f"{public_sha}.pdf")
        amended_copy = amended_pdf.with_name(f"{amended_sha}.pdf")
        public_pdf.rename(public_copy)
        amended_pdf.rename(amended_copy)

        manifest = {
            "schema_version": 1,
            "mode": "proactive_amendment",
            "application_number": "123456",
            "publication_number": "CN123A",
            "inputs": [
                {
                    "role": "public_text",
                    "copy_path": str(public_copy.relative_to(self.root)),
                    "copy_sha256": public_sha,
                    "media_type": "application/pdf",
                    "source_kind": "user_file",
                },
                {
                    "role": "amended_claims",
                    "copy_path": str(amended_copy.relative_to(self.root)),
                    "copy_sha256": amended_sha,
                    "media_type": "application/pdf",
                    "source_kind": "user_file",
                },
            ],
        }
        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        manifest_rel = f"proactive_amendments/input_manifests/{manifest_sha}.json"
        manifest_path = self.root / manifest_rel
        manifest_path.parent.mkdir(parents=True)
        manifest_path.write_bytes(manifest_bytes)

        target_result = {
            "task_key": "target_patent",
            "attempt_id": "attempt_001",
            "task_id": "CN123A",
            "mode": "target_patent",
            "status": "success",
            "method": "public_pdf",
            "file_path": str(target_fulltext.relative_to(self.root)),
            "char_count": len(target_text),
            "doc_id": "CN123A",
            "patent_title": "Test patent",
            "filing_date": "20220102",
            "publication_date": "20230102",
            "priority_dates": ["20220101"],
            "claims_count": 42,
            "claims_section": {
                "status": "complete",
                "source": "selected_fulltext",
                "claim_count": 42,
                "claim_numbers": list(range(1, 43)),
                "section_boundary": "heading",
            },
            "attempts": [{
                "source": "local_public_pdf",
                "status": "success",
                "source_copy_path": str(public_copy.relative_to(self.root)),
                "source_copy_sha256": public_sha,
            }],
        }
        target_result_path = target_dir / "result.json"
        target_result_path.write_text(json.dumps(target_result), encoding="utf-8")

        claims_dir = self.root / "attempts" / "proactive_amended_claims" / "attempt_001"
        claims_dir.mkdir(parents=True)
        claims_text = "## Claims\n" + "\n".join(
            f"{number}. 一种修改后的装置，包括新模块{number}。"
            for number in range(1, 31)
        ) + "\n"
        claims_fulltext = claims_dir / "normalized.md"
        claims_fulltext.write_text(claims_text, encoding="utf-8")
        claims_result = {
            "task_key": "proactive_amended_claims",
            "attempt_id": "attempt_001",
            "mode": "proactive_amended_claims",
            "status": "success",
            "file_path": str(claims_fulltext.relative_to(self.root)),
            "char_count": len(claims_text),
            "source_copy_path": str(amended_copy.relative_to(self.root)),
            "source_copy_sha256": amended_sha,
            "claims_count": 30,
            "claims_section": {
                "status": "complete",
                "source": "selected_amended_claims",
                "claim_count": 30,
                "claim_numbers": list(range(1, 31)),
                "section_boundary": "eof",
            },
        }
        claims_result_path = claims_dir / "result.json"
        claims_result_path.write_text(json.dumps(claims_result), encoding="utf-8")

        state = {
            "revision": 0,
            "target_patent": {
                "task_key": "target_patent",
                "selected_f_attempt": "attempt_001",
                "selected_result_file": str(target_result_path.relative_to(self.root)),
                "selected_fulltext_file": str(target_fulltext.relative_to(self.root)),
            },
            "tasks": {
                "target_patent": {
                    "agent": "fetch",
                    "status": "completed",
                    "selected_attempt": "attempt_001",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "completed",
                        "attempt_dir": str(target_dir.relative_to(self.root)),
                        "output_file": str(target_result_path.relative_to(self.root)),
                        "input_files": [str(public_copy.relative_to(self.root))],
                        "artifact_files": [str(target_fulltext.relative_to(self.root))],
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
                        "attempt_dir": str(claims_dir.relative_to(self.root)),
                        "output_file": str(claims_result_path.relative_to(self.root)),
                        "input_files": [str(amended_copy.relative_to(self.root))],
                        "artifact_files": [str(claims_fulltext.relative_to(self.root))],
                        "result_sha256": hashlib.sha256(claims_result_path.read_bytes()).hexdigest(),
                    }],
                },
                "feature": {
                    "agent": "feature",
                    "status": "completed" if selected_feature else "running",
                    "selected_attempt": selected_feature,
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": feature_status,
                    }],
                },
            },
            "review_basis": {
                "mode": "proactive_amendment",
                "application_number": "123456",
                "publication_number": "CN123A",
                "input_manifest_file": manifest_rel,
                "input_manifest_sha256": manifest_sha,
                "public_text": {"path": str(public_copy.relative_to(self.root)), "sha256": public_sha},
                "amended_claims": {"path": str(amended_copy.relative_to(self.root)), "sha256": amended_sha},
                "article_33": {"status": "not_reviewed"},
                "selected_amended_claims": {
                    "task_key": "proactive_amended_claims",
                    "selected_attempt": "attempt_001",
                    "result_file": str(claims_result_path.relative_to(self.root)),
                    "result_sha256": hashlib.sha256(claims_result_path.read_bytes()).hexdigest(),
                    "fulltext_file": str(claims_fulltext.relative_to(self.root)),
                    "fulltext_sha256": hashlib.sha256(claims_fulltext.read_bytes()).hexdigest(),
                },
            },
        }
        (self.root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")

        # Build the historical public-claims task_info before switching basis.
        old_state = json.loads(json.dumps(state))
        old_state.pop("review_basis")
        old_state["tasks"].pop("proactive_amended_claims")
        old_state["tasks"].pop("feature")
        (self.root / "workflow_state.json").write_text(json.dumps(old_state), encoding="utf-8")
        old_payload = BUILDER.build_task_info(self.root)
        BUILDER.write_task_info(self.root, old_payload)
        (self.root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
        return state, target_result_path, claims_result_path

    def add_review_support_fetch(self, state, *, status="completed", classification="review_support"):
        """Add one state-bound support Fetch to a proactive migration fixture."""
        support_doc_id = "reference-opinion"
        task_key = f"fetch_support_{support_doc_id}"
        title = "参考意见"
        attempt_dir = self.root / "attempts" / task_key / "attempt_001"
        attempt_dir.mkdir(parents=True)
        fulltext = attempt_dir / "fulltext.md"
        fulltext.write_text("审查辅助材料。\n", encoding="utf-8")
        result_path = attempt_dir / "result.json"
        result = {
            "task_key": task_key,
            "attempt_id": "attempt_001",
            "mode": "review_support_document",
            "status": "success",
            "support_doc_id": support_doc_id,
            "title": title,
            "classification": classification,
            "file_path": str(fulltext.relative_to(self.root)),
        }
        result_path.write_text(json.dumps(result), encoding="utf-8")
        result_hash = hashlib.sha256(result_path.read_bytes()).hexdigest()
        fulltext_hash = hashlib.sha256(fulltext.read_bytes()).hexdigest()
        result_rel = str(result_path.relative_to(self.root))
        fulltext_rel = str(fulltext.relative_to(self.root))
        state["review_support_documents"] = {
            support_doc_id: {
                "classification": "review_support",
                "title": title,
                "task_key": task_key,
                "selected_attempt": "attempt_001",
                "result_file": result_rel,
                "result_sha256": result_hash,
                "fulltext_file": fulltext_rel,
                "fulltext_sha256": fulltext_hash,
            }
        }
        state["tasks"][task_key] = {
            "agent": "fetch",
            "status": "completed" if status == "completed" else "running",
            "selected_attempt": "attempt_001" if status == "completed" else None,
            "attempts": [{
                "attempt_id": "attempt_001",
                "status": status,
                "attempt_dir": str(attempt_dir.relative_to(self.root)),
                "output_file": result_rel,
                "input_files": [],
                "artifact_files": [fulltext_rel],
                "classification": classification,
                "support_doc_id": support_doc_id,
                "result_sha256": result_hash,
            }],
        }
        return state

    def test_builds_and_writes_claims_from_ocr_fulltext(self):
        self.make_target("""## (57) 摘要
这是摘要中的说明书解释。

1. 一种信息隐藏方法，其特征在于包括：步骤3、隐写编码分析；步骤4、编码优化。

2. 根据权利要求1所述的方法，其特征在于：Y = {S1, S2}。

3. 根据权利要求2所述的方法，其特征在于：执行第三步骤。

## 技术领域
说明书称编码优化通过同义词替换填补缺失编码状态。
""")
        payload = BUILDER.build_task_info(self.root)
        BUILDER.write_task_info(self.root, payload)

        saved = json.loads((self.root / "task_info.json").read_text(encoding="utf-8"))
        self.assertEqual([claim["depends_on"] for claim in saved["claims"]], [[], [1], [2]])
        self.assertEqual(saved["claims"][0]["text"], "一种信息隐藏方法，其特征在于包括：步骤3、隐写编码分析；步骤4、编码优化。")
        self.assertNotIn("同义词替换", json.dumps(saved["claims"], ensure_ascii=False))
        self.assertEqual(saved["target_fetch"]["task_key"], "fetch:target")
        self.assertEqual(saved["claims_source"]["claim_count"], 3)
        state = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["prior_art_cutoff_date"], "20220101")
        self.assertEqual(BUILDER.validate_task_info(saved), [])

    def test_accepts_canonical_bold_english_claims(self):
        self.make_target("""# Test patent

## Abstract
Short abstract.

## Description
Description text.

## Claims
**Claim 1:** A method comprising encoding a sentence.

**Claim 2:** The method of claim 1, wherein values 7 and 9 are measured.
""")
        claims = BUILDER.build_task_info(self.root)["claims"]

        self.assertEqual(len(claims), 2)
        self.assertEqual(claims[1]["depends_on"], [1])
        self.assertEqual(claims[1]["type"], "dependent")

    def test_uses_declared_claim_count_before_numbered_description_text(self):
        self.make_target("""1. 一种信息处理系统，包括处理器。
2. 根据权利要求1所述的系统，其中所述处理器执行提取。
说明书段落 110)，用于说明页面取向。
""")

        claims = BUILDER.build_task_info(self.root)["claims"]

        self.assertEqual([claim["claim_number"] for claim in claims], [1, 2])

    def test_refuses_even_formatting_only_overwrite_after_downstream_started(self):
        self.make_target("## Claims\n1. 一种方法包括：步骤一。\n2. 根据权利要求1所述的方法。\n")
        payload = BUILDER.build_task_info(self.root)
        BUILDER.write_task_info(self.root, payload)
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"] = {"feature": {"agent": "feature", "attempts": [{"attempt_id": "attempt_001"}]}}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        (self.root / "task_info.json").write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
            BUILDER.build_task_info(self.root)

    def test_proactive_basis_can_replace_old_superseded_feature_task_info(self):
        self.make_proactive_migration_case()

        payload = BUILDER.build_task_info(self.root)
        self.assertEqual(len(payload["claims"]), 30)
        BUILDER.write_task_info(self.root, payload)
        saved = json.loads((self.root / "task_info.json").read_text(encoding="utf-8"))
        self.assertEqual(len(saved["claims"]), 30)
        self.assertEqual(saved["claims_source"]["source_type"], "amended_claims")

    def test_normal_mode_still_rejects_superseded_feature_history(self):
        state, _target_result_path, _claims_result_path = self.make_proactive_migration_case()
        state.pop("review_basis")
        state["tasks"].pop("proactive_amended_claims")
        (self.root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
        # Force a real rebuild attempt; an identical canonical payload is
        # harmless and is intentionally allowed by the existing writer.
        task_info = json.loads((self.root / "task_info.json").read_text(encoding="utf-8"))
        (self.root / "task_info.json").write_text(json.dumps(task_info), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
            BUILDER.build_task_info(self.root)

    def test_proactive_basis_rejects_non_superseded_feature_history(self):
        state, _target_result_path, _claims_result_path = self.make_proactive_migration_case(feature_status="completed")
        state["tasks"]["feature"]["selected_attempt"] = None
        (self.root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
            BUILDER.build_task_info(self.root)

    def test_proactive_basis_accepts_failed_history_plus_superseded_feature(self):
        state, _target_result_path, _claims_result_path = self.make_proactive_migration_case()
        state["tasks"]["feature"]["attempts"] = [
            {"attempt_id": "attempt_001", "status": "failed"},
            {"attempt_id": "attempt_002", "status": "interrupted"},
            {"attempt_id": "attempt_003", "status": "superseded"},
        ]
        (self.root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")

        payload = BUILDER.build_task_info(self.root)
        self.assertEqual(len(payload["claims"]), 30)

    def test_proactive_basis_rejects_selected_superseded_feature(self):
        state, _target_result_path, _claims_result_path = self.make_proactive_migration_case()
        state["tasks"]["feature"]["selected_attempt"] = "attempt_001"
        (self.root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
            BUILDER.build_task_info(self.root)

    def test_proactive_basis_rejects_running_feature_history(self):
        self.make_proactive_migration_case(feature_status="running")

        with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
            BUILDER.build_task_info(self.root)

    def test_proactive_basis_ignores_completed_selected_review_support_history(self):
        state, _target_result_path, _claims_result_path = self.make_proactive_migration_case()
        self.add_review_support_fetch(state)
        (self.root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")

        payload = BUILDER.build_task_info(self.root)
        self.assertEqual(len(payload["claims"]), 30)

    def test_proactive_basis_does_not_ignore_running_or_malformed_support_fetch(self):
        state, _target_result_path, _claims_result_path = self.make_proactive_migration_case()
        self.add_review_support_fetch(state, status="running")
        (self.root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
            BUILDER.build_task_info(self.root)

    def test_proactive_basis_does_not_ignore_malformed_support_fetch(self):
        state, _target_result_path, _claims_result_path = self.make_proactive_migration_case()
        self.add_review_support_fetch(state, classification="prior_art")
        (self.root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
            BUILDER.build_task_info(self.root)

    def test_proactive_basis_does_not_ignore_unregistered_or_normal_fetch_history(self):
        state, _target_result_path, _claims_result_path = self.make_proactive_migration_case()
        state["tasks"]["fetch_CN999A"] = {
            "agent": "fetch",
            "status": "completed",
            "selected_attempt": "attempt_001",
            "attempts": [{"attempt_id": "attempt_001", "status": "completed"}],
        }
        (self.root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
            BUILDER.build_task_info(self.root)

    def test_normal_mode_does_not_ignore_review_support_fetch_history(self):
        state, _target_result_path, _claims_result_path = self.make_proactive_migration_case()
        self.add_review_support_fetch(state)
        state.pop("review_basis")
        state["tasks"].pop("proactive_amended_claims")
        (self.root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
        (self.root / "task_info.json").write_bytes((self.root / "task_info.json").read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
            BUILDER.build_task_info(self.root)


if __name__ == "__main__":
    unittest.main()
