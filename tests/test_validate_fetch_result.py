import importlib.util
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / ".agents/skills/fetch-document/scripts/validate_fetch_result.py"
SPEC = importlib.util.spec_from_file_location("validate_fetch_result", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(MODULE)


def comparative_result(root: Path, input_origin: str) -> dict:
    (root / "task_info.json").write_text(
        json.dumps({"publication_number": "CN1A"}), encoding="utf-8"
    )
    artifact = root / "fulltext.md"
    artifact.write_text("full text", encoding="utf-8")
    if input_origin == "screen_selected":
        (root / "screen.json").write_text(json.dumps({
            "need_fulltext": [{
                "doc_id": "CN2A", "doc_type": "patent",
                "source_round_id": "round_001", "search_goal": "novelty_search",
                "d_result_file": "screen.json",
            }],
            "optional_fulltext": [],
        }), encoding="utf-8")
    local_attempt = None
    if input_origin == "user_local_pdf":
        payload = b"%PDF-1.7\nlocal patent"
        digest = hashlib.sha256(payload).hexdigest()
        source_copy = root / "manual_inputs" / "patent_pdf" / f"{digest}.pdf"
        source_copy.parent.mkdir(parents=True, exist_ok=True)
        source_copy.write_bytes(payload)
        local_attempt = {
            "source": "local_pdf", "status": "success",
            "source_copy_path": str(source_copy.relative_to(root)),
            "source_copy_sha256": digest,
            "observed_publication_number": "CN2A",
        }
    result = MODULE.template_for_mode(
        "comparative_docs", MODULE.load_contract(), input_origin=input_origin,
    )
    result.update({
        "task_key": "fetch_CN2A", "attempt_id": "attempt_001", "task_id": "CN1A",
        "status": "success", "file_path": "fulltext.md", "char_count": len("full text"),
        "error_code": None, "error": None, "doc_id": "CN2A",
        "source_round_id": "round_001", "search_goal": "novelty_search",
        "publication_date": "20200101", "filing_date": "20190101",
        "priority_dates": ["20190101"], "has_formula": False, "formula_count": 0,
        "batch_id": "batch_001" if input_origin == "screen_selected" else None,
        "d_result_file": "screen.json" if input_origin == "screen_selected" else None,
        "method": "local_pdf_ocr" if input_origin == "user_local_pdf" else "google_patents_pdf",
        "attempts": (
            [local_attempt,
             {"source": "paddleocr_vl", "status": "success"}]
            if input_origin == "user_local_pdf"
            else [{
                "source": "google_patents", "status": "success",
                "identity_match": True, "complete": True,
                "source_url": "https://patents.google.com/patent/CN2A/en",
            }, {"source": "google_patents_pdf", "status": "success"}]
        ),
    })
    return result


class ValidateFetchResultTest(unittest.TestCase):
    def test_paper_template_contains_canonical_fields(self):
        template = MODULE.template_for_mode("paper_doi", MODULE.load_contract())
        for field in (
            "task_id", "method", "char_count", "identity_check", "error_code", "error"
        ):
            self.assertIn(field, template)

    def test_success_requires_complete_attempt_and_exact_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            artifact = cwd / "fulltext.md"
            artifact.write_text("paper text", encoding="utf-8")
            result = MODULE.template_for_mode("paper_doi", MODULE.load_contract())
            result.update({
                "task_key": "fetch:NPL:p1",
                "attempt_id": "attempt_001",
                "task_id": "task_1",
                "doc_id": "NPL:p1",
                "external_doc_id": "p1",
                "source_type": "scholar_paper",
                "doi": "10.1/example",
                "title": "Example",
                "downloaded_file": "paper.pdf",
                "status": "success",
                "method": "annas_article_download_ocr",
                "file_path": "fulltext.md",
                "char_count": 10,
                "attempts": [{"source": "annas_article_download", "status": "success"}],
                "error_code": None,
                "error": None,
                "identity_check": {
                    "status": "passed",
                    "expected_title": "Example",
                    "observed_title": "Example",
                    "observed_doi": "10.1/example",
                    "evidence": "header"
                },
            })
            self.assertEqual(
                MODULE.validate_result(
                    result, "paper_doi", "fetch:NPL:p1", "attempt_001", "fulltext.md", cwd
                ),
                [],
            )

    def test_success_does_not_accept_artifact_outside_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace" / "CN1A"
            workspace.mkdir(parents=True)
            (root / "fulltext.md").write_text("paper text", encoding="utf-8")
            result = {
                "task_key": "fetch:CN2A", "attempt_id": "attempt_001",
                "task_id": "CN1A", "mode": "comparative_docs", "status": "success",
                "method": "google_patents_html", "file_path": "fulltext.md",
                "char_count": 10, "attempts": [{"source": "google_patents", "status": "success"}],
                "error_code": None, "error": None, "batch_id": "fetch_CN2A",
                "doc_id": "CN2A", "source_round_id": "round:1",
                "search_goal": "novelty_search", "d_result_file": "screen.json",
                "publication_date": "20200101", "filing_date": "20190101",
                "priority_dates": ["20190101"], "has_formula": False, "formula_count": 0,
            }
            errors = MODULE.validate_result(
                result, "comparative_docs", "fetch:CN2A", "attempt_001",
                "fulltext.md", workspace,
            )
            self.assertIn("formal artifact is missing", errors)

    def test_application_number_target_requires_discovery_and_matched_page_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = root / "fulltext.md"
            artifact.write_text("complete text", encoding="utf-8")
            result = MODULE.template_for_mode("target_patent", MODULE.load_contract())
            result.update({
                "task_key": "target_patent", "attempt_id": "attempt_001", "task_id": "CN117000001A",
                "doc_id": "CN117000001A", "batch_id": None, "patent_title": "Example",
                "publication_date": "20240101", "filing_date": "20230322", "priority_dates": ["20230322"],
                "has_formula": False, "formula_count": 0, "claims_count": 1,
                "claims_section": {"status": "complete", "source": "selected_fulltext", "claim_count": 1, "claim_numbers": [1], "section_boundary": "eof"},
                "status": "success", "method": "google_patents_html",
                "file_path": "fulltext.md", "char_count": len("complete text"), "error_code": None, "error": None,
                "attempts": [
                    {"source": "google_patents_application_discovery", "status": "success"},
                    {"source": "google_patents", "status": "success", "application_identity_status": "mismatch"},
                ],
                "requested_application_number": "202310293663.6",
                "resolved_publication_number": "CN117000001A",
                "observed_application_number": "CN202310293663.6",
                "application_identity_status": "passed",
            })
            errors = MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root)
            self.assertTrue(any("page identity attempt" in error for error in errors))
            wrong_task_id = dict(result)
            wrong_task_id["task_id"] = "202310293663.6"
            self.assertTrue(any("task_id must equal resolved publication" in error for error in MODULE.validate_result(
                wrong_task_id, "target_patent", "target_patent", "attempt_001", "fulltext.md", root
            )))
            result["attempts"][1]["application_identity_status"] = "passed"
            result["observed_application_number"] = "202300000000.0"
            self.assertTrue(any("observed_application_number mismatch" in error for error in MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root)))

    def test_comparative_contract_allows_local_pdf_ocr(self):
        contract = MODULE.load_contract()["modes"]["comparative_docs"]
        methods = contract["methods"]
        self.assertIn("local_pdf_ocr", methods)
        self.assertEqual(
            contract["input_origins"],
            ["screen_selected", "user_publication_id", "user_local_pdf"],
        )

    def test_comparative_input_origin_branches_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for input_origin in ("screen_selected", "user_publication_id", "user_local_pdf"):
                with self.subTest(input_origin=input_origin):
                    result = comparative_result(root, input_origin)
                    self.assertEqual(MODULE.validate_result(
                        result, "comparative_docs", "fetch_CN2A", "attempt_001",
                        "fulltext.md", root, allow_legacy_comparative=False,
                        expected_input_origin=input_origin,
                    ), [])

            screen = comparative_result(root, "screen_selected")
            screen["batch_id"] = None
            self.assertIn("screen_selected requires non-empty batch_id", MODULE.validate_result(
                screen, "comparative_docs", "fetch_CN2A", "attempt_001",
                "fulltext.md", root, allow_legacy_comparative=False,
            ))

            direct = comparative_result(root, "user_publication_id")
            direct.update(batch_id="batch_001", d_result_file="screen.json")
            self.assertIn(
                "user_publication_id requires null batch_id and d_result_file",
                MODULE.validate_result(
                    direct, "comparative_docs", "fetch_CN2A", "attempt_001",
                    "fulltext.md", root, allow_legacy_comparative=False,
                ),
            )

            spoofed = comparative_result(root, "user_publication_id")
            spoofed["attempts"] = [{"source": "google_patents", "status": "failed"}]
            spoof_errors = MODULE.validate_result(
                spoofed, "comparative_docs", "fetch_CN2A", "attempt_001",
                "fulltext.md", root, allow_legacy_comparative=False,
            )
            self.assertIn(
                "successful online comparative acquisition lacks exact publication identity evidence",
                spoof_errors,
            )

            wrong_namespace = comparative_result(root, "user_publication_id")
            self.assertIn(
                "comparative_docs task_key must equal fetch_{doc_id}",
                MODULE.validate_result(
                    wrong_namespace, "comparative_docs", "fetch_CN3A", "attempt_001",
                    "fulltext.md", root, allow_legacy_comparative=False,
                ),
            )

            local = comparative_result(root, "user_local_pdf")
            local["attempts"].append({"source": "google_patents_pdf", "status": "failed"})
            self.assertTrue(any(
                error.startswith("local_pdf_ocr attempts must use only local PDF or OCR sources")
                for error in MODULE.validate_result(
                    local, "comparative_docs", "fetch_CN2A", "attempt_001",
                    "fulltext.md", root, allow_legacy_comparative=False,
                )
            ))

            local = comparative_result(root, "user_local_pdf")
            local_attempt = local["attempts"][0]
            local_attempt["source_copy_sha256"] = "0" * 64
            self.assertIn(
                "user_local_pdf source hash mismatch",
                MODULE.validate_result(
                    local, "comparative_docs", "fetch_CN2A", "attempt_001",
                    "fulltext.md", root, allow_legacy_comparative=False,
                ),
            )

            local = comparative_result(root, "user_local_pdf")
            local["attempts"][0]["observed_publication_number"] = "CN3A"
            self.assertIn(
                "user_local_pdf observed_publication_number mismatch",
                MODULE.validate_result(
                    local, "comparative_docs", "fetch_CN2A", "attempt_001",
                    "fulltext.md", root, allow_legacy_comparative=False,
                ),
            )

            local = comparative_result(root, "user_local_pdf")
            local.update(status="failed", file_path=None, char_count=None,
                         error_code="identity_mismatch", error="wrong publication")
            local["attempts"][0].update(status="failed", observed_publication_number="CN3A")
            self.assertEqual(MODULE.validate_result(
                local, "comparative_docs", "fetch_CN2A", "attempt_001",
                "fulltext.md", root, allow_legacy_comparative=False,
            ), [])

            missing_identity = comparative_result(root, "user_local_pdf")
            missing_identity["doc_id"] = None
            missing_identity["attempts"][0]["observed_publication_number"] = None
            errors = MODULE.validate_result(
                missing_identity, "comparative_docs", "fetch_CN2A", "attempt_001",
                "fulltext.md", root, allow_legacy_comparative=False,
            )
            self.assertIn(
                "comparative_docs doc_id must be a non-empty publication identifier", errors,
            )

            screen = comparative_result(root, "screen_selected")
            (root / "screen.json").write_text(json.dumps({
                "need_fulltext": [], "optional_fulltext": [],
            }), encoding="utf-8")
            self.assertIn(
                "screen_selected candidate is not uniquely bound to the Screen queue",
                MODULE.validate_result(
                    screen, "comparative_docs", "fetch_CN2A", "attempt_001",
                    "fulltext.md", root, allow_legacy_comparative=False,
                ),
            )

            wrong_case = comparative_result(root, "user_publication_id")
            wrong_case["task_id"] = wrong_case["doc_id"]
            self.assertIn(
                "comparative_docs task_id must equal task_info publication_number",
                MODULE.validate_result(
                    wrong_case, "comparative_docs", "fetch_CN2A", "attempt_001",
                    "fulltext.md", root, allow_legacy_comparative=False,
                ),
            )

    def test_legacy_comparative_is_readable_but_new_cli_requires_origin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = comparative_result(root, "user_publication_id")
            legacy.pop("input_origin")
            self.assertEqual(MODULE.validate_result(
                legacy, "comparative_docs", "fetch_CN2A", "attempt_001",
                "fulltext.md", root,
            ), [])
            self.assertTrue(any(
                "input_origin" in error for error in MODULE.validate_result(
                    legacy, "comparative_docs", "fetch_CN2A", "attempt_001",
                    "fulltext.md", root, allow_legacy_comparative=False,
                )
            ))

            command = [
                sys.executable, str(SCRIPT), "--workspace-root", str(root),
                "--result-file", str(root / "result.json"), "--mode", "comparative_docs",
                "--task-key", "fetch_CN2A", "--attempt-id", "attempt_001",
                "--fulltext-output-file", "fulltext.md", "--print-template",
            ]
            missing = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("comparative_docs requires --input-origin", missing.stderr)

            generated = subprocess.run(
                command + ["--input-origin", "user_publication_id"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(generated.returncode, 0, generated.stderr)
            template = json.loads(generated.stdout)
            self.assertEqual(template["input_origin"], "user_publication_id")
            self.assertEqual(template["task_id"], "CN1A")

    def test_target_application_identity_accepts_known_publication_with_matched_page(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = root / "fulltext.md"
            artifact.write_text("complete text", encoding="utf-8")
            result = MODULE.template_for_mode("target_patent", MODULE.load_contract())
            result.update({
                "task_key": "target_patent", "attempt_id": "attempt_001", "task_id": "CN117000001A",
                "doc_id": "CN117000001A", "batch_id": None, "patent_title": "Example",
                "publication_date": "20240101", "filing_date": "20230322", "priority_dates": ["20230322"],
                "has_formula": False, "formula_count": 0, "claims_count": 1,
                "claims_section": {"status": "complete", "source": "selected_fulltext", "claim_count": 1, "claim_numbers": [1], "section_boundary": "eof"},
                "status": "success", "method": "google_patents_html",
                "file_path": "fulltext.md", "char_count": len("complete text"), "error_code": None, "error": None,
                "attempts": [
                    {"source": "google_patents_application_discovery", "status": "success"},
                    {"source": "google_patents", "status": "success", "application_identity_status": "passed"},
                ],
                "requested_application_number": "202310293663.6",
                "resolved_publication_number": "CN117000001A",
                "observed_application_number": "CN202310293663.6",
                "application_identity_status": "passed",
            })
            self.assertEqual(MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root), [])
            direct = dict(result)
            direct["attempts"] = [result["attempts"][1]]
            self.assertEqual(MODULE.validate_result(direct, "target_patent", "target_patent", "attempt_001", "fulltext.md", root), [])
            direct["attempts"] = []
            self.assertTrue(any("page identity attempt" in error for error in MODULE.validate_result(direct, "target_patent", "target_patent", "attempt_001", "fulltext.md", root)))
            direct["attempts"] = [result["attempts"][1]]
            legacy = dict(result)
            for field in ("requested_application_number", "resolved_publication_number", "observed_application_number", "application_identity_status"):
                legacy.pop(field)
            self.assertEqual(MODULE.validate_result(legacy, "target_patent", "target_patent", "attempt_001", "fulltext.md", root), [])
            result["observed_application_number"] = "202300000000.0"
            self.assertTrue(any("observed_application_number mismatch" in error for error in MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root)))
            result.update({"application_identity_status": "mismatch", "status": "partial", "file_path": None, "char_count": None})
            result["attempts"] = [{"source": "google_patents_application_discovery", "status": "success"}]
            self.assertTrue(any("page identity attempt" in error for error in MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root)))
            direct["application_identity_status"] = "no_match"
            direct["status"] = "partial"
            direct["file_path"] = None
            direct["char_count"] = None
            self.assertTrue(any("discovery-only" in error for error in MODULE.validate_result(direct, "target_patent", "target_patent", "attempt_001", None, root)))

    def test_target_application_identity_accepts_only_verified_local_public_pdf(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = b"%PDF-1.4\nlocal public PDF"
            digest = hashlib.sha256(payload).hexdigest()
            source = root / "manual_inputs" / "patent_pdf" / f"{digest}.pdf"
            source.parent.mkdir(parents=True)
            source.write_bytes(payload)
            artifact = root / "fulltext.md"
            artifact.write_text("complete text", encoding="utf-8")
            result = MODULE.template_for_mode("target_patent", MODULE.load_contract())
            result.update({
                "task_key": "target_patent", "attempt_id": "attempt_001", "task_id": "CN117000001A",
                "doc_id": "CN117000001A", "batch_id": None, "patent_title": "Example",
                "publication_date": None, "filing_date": None, "priority_dates": [],
                "has_formula": False, "formula_count": 0, "claims_count": 1,
                "claims_section": {"status": "complete", "source": "selected_fulltext", "claim_count": 1, "claim_numbers": [1], "section_boundary": "eof"},
                "status": "success", "method": "public_pdf",
                "file_path": "fulltext.md", "char_count": len("complete text"), "error_code": None, "error": None,
                "attempts": [{
                    "source": "local_public_pdf", "status": "success", "application_identity_status": "passed",
                    "source_copy_path": str(source.relative_to(root)), "source_copy_sha256": digest,
                    "observed_publication_number": "CN117000001A", "expected_title": "Example", "observed_title": "Example",
                }, {"source": "pypdf", "status": "success"}],
                "requested_application_number": "202310293663.6",
                "resolved_publication_number": "CN117000001A",
                "observed_application_number": "CN202310293663.6",
                "application_identity_status": "passed",
            })
            self.assertEqual(MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root), [])
            result["attempts"][0]["source_copy_sha256"] = "0" * 64
            self.assertIn("local public PDF source hash mismatch", MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root))
            result["attempts"] = [{"source": "local_public_pdf", "status": "success"}]
            self.assertTrue(any("identity attempt" in error for error in MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root)))

    def test_manual_paper_and_external_sources_bind_staged_content(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = root / "fulltext.md"
            artifact.write_text("verified text", encoding="utf-8")

            paper_payload = b"# Exact paper\n"
            paper_digest = hashlib.sha256(paper_payload).hexdigest()
            paper_source = root / "manual_inputs" / "paper_fulltext" / f"{paper_digest}.md"
            paper_source.parent.mkdir(parents=True)
            paper_source.write_bytes(paper_payload)
            paper = MODULE.template_for_mode("paper_doi", MODULE.load_contract())
            paper.update({
                "task_key": "fetch_NPL_p1", "attempt_id": "attempt_001",
                "task_id": "CN1A", "doc_id": "NPL:p1", "external_doc_id": "p1",
                "source_type": "scholar_paper", "doi": "10.1/example", "title": "Exact paper",
                "downloaded_file": None, "status": "success", "method": "manual_fulltext_ocr",
                "file_path": "fulltext.md", "char_count": len("verified text"),
                "attempts": [{
                    "source": "manual_fulltext", "status": "success",
                    "source_copy_path": str(paper_source.relative_to(root)),
                    "source_copy_sha256": paper_digest,
                }],
                "error_code": None, "error": None,
                "identity_check": {
                    "status": "passed", "expected_title": "Exact paper",
                    "observed_title": "Exact paper", "observed_doi": "10.1/example",
                    "evidence": "header",
                },
            })
            self.assertEqual(MODULE.validate_result(
                paper, "paper_doi", "fetch_NPL_p1", "attempt_001", "fulltext.md", root,
            ), [])
            paper_source.write_bytes(b"changed")
            self.assertIn("manual_fulltext_ocr source hash mismatch", MODULE.validate_result(
                paper, "paper_doi", "fetch_NPL_p1", "attempt_001", "fulltext.md", root,
            ))

            external_payload = b"registered evidence"
            external_digest = hashlib.sha256(external_payload).hexdigest()
            external_source = root / "manual_inputs" / "external_document" / f"{external_digest}.txt"
            external_source.parent.mkdir(parents=True)
            external_source.write_bytes(external_payload)
            external = MODULE.template_for_mode("external_document", MODULE.load_contract())
            external.update({
                "task_key": "fetch_NPL_e1", "attempt_id": "attempt_001",
                "task_id": "CN1A", "external_doc_id": "e1", "source_type": "standard",
                "source_path": str(external_source.relative_to(root)),
                "status": "success", "method": "local_text", "file_path": "fulltext.md",
                "char_count": len("verified text"),
                "attempts": [{"source": "local_text", "status": "success"}],
                "error_code": None, "error": None,
            })
            self.assertEqual(MODULE.validate_result(
                external, "external_document", "fetch_NPL_e1", "attempt_001",
                "fulltext.md", root,
            ), [])

    def test_local_pdf_ocr_rejects_online_attempts(self):
        for source in (
            "epo_mcp", "google_patents_pdf", "WebSearch", "WebFetch", "public_pdf"
        ):
            with self.subTest(source=source):
                errors = MODULE.validate_result(
                    {
                        "mode": "comparative_docs",
                        "task_key": "fetch_CN2A",
                        "attempt_id": "attempt_001",
                        "method": "local_pdf_ocr",
                        "attempts": [{"source": source, "status": "failed"}],
                    },
                    "comparative_docs",
                    "fetch_CN2A",
                    "attempt_001",
                    None,
                    Path("/tmp"),
                )
                self.assertTrue(any(
                    error.startswith(
                        "local_pdf_ocr attempts must use only local PDF or OCR sources"
                    )
                    for error in errors
                ))

    def test_review_support_document_is_local_markdown_and_not_npl(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_bytes = b"%PDF-1.7\nuser review notes"
            source_sha256 = hashlib.sha256(source_bytes).hexdigest()
            source = (
                root / "manual_inputs" / "review_support_document"
                / f"{source_sha256}.pdf"
            )
            source.parent.mkdir(parents=True)
            source.write_bytes(source_bytes)
            artifact = root / "attempts/fetch_support_architecture-notes/attempt_001/artifacts/fulltext.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text("# Architecture notes\n\nUser-provided context.", encoding="utf-8")
            result = MODULE.template_for_mode(
                "review_support_document", MODULE.load_contract()
            )
            result.update({
                "task_key": "fetch_support_architecture-notes",
                "attempt_id": "attempt_001",
                "task_id": "CN1A",
                "status": "success",
                "method": "local_pdf_ocr",
                "file_path": str(artifact.relative_to(root)),
                "char_count": len(artifact.read_text(encoding="utf-8")),
                "attempts": [
                    {"source": "local_pdf", "status": "success"},
                    {"source": "paddleocr_vl", "status": "success"},
                ],
                "error_code": None,
                "error": None,
                "support_doc_id": "architecture-notes",
                "title": "Architecture notes",
                "source_type": "user_provided",
                "source_path": str(source.relative_to(root)),
                "source_sha256": source_sha256,
                "classification": "review_support",
            })
            self.assertEqual(MODULE.validate_result(
                result,
                "review_support_document",
                "fetch_support_architecture-notes",
                "attempt_001",
                str(artifact.relative_to(root)),
                root,
            ), [])

            result["task_key"] = "fetch_NPL_architecture-notes"
            errors = MODULE.validate_result(
                result,
                "review_support_document",
                "fetch_NPL_architecture-notes",
                "attempt_001",
                str(artifact.relative_to(root)),
                root,
            )
            self.assertTrue(any("must equal fetch_support" in error for error in errors))

    def test_local_pdf_ocr_accepts_declared_local_sources(self):
        errors = MODULE.validate_result(
            {
                "mode": "comparative_docs",
                "task_key": "fetch_CN2A",
                "attempt_id": "attempt_001",
                "method": "local_pdf_ocr",
                "attempts": [
                    {"source": "local_pdf", "status": "success"},
                    {"source": "paddleocr_vl", "status": "success"},
                ],
            },
            "comparative_docs",
            "fetch_CN2A",
            "attempt_001",
            None,
            Path("/tmp"),
        )
        self.assertFalse(any(
            error.startswith(
                "local_pdf_ocr attempts must use only local PDF or OCR sources"
            )
            for error in errors
        ))

    def test_case_document_accepts_first_oa_and_rejects_round_two_identity_mismatch(self):
        for skills in (".agents/skills", ".claude/skills"):
            with self.subTest(skills=skills):
                script = SCRIPT.parents[4] / skills / "fetch-document/scripts/validate_fetch_result.py"
                spec = importlib.util.spec_from_file_location("first_oa_fetch_validator", script)
                module = importlib.util.module_from_spec(spec)
                assert spec.loader
                spec.loader.exec_module(module)
                self.check_first_oa_identity(module)

    def check_first_oa_identity(self, module):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "reply_rounds/oa_01_reply/inputs/previous_office_action"
            source.mkdir(parents=True)
            content = b"%PDF-1.7\nfirst office action"
            digest = hashlib.sha256(content).hexdigest()
            copied = source / f"{digest}.pdf"
            copied.write_bytes(content)
            artifact = root / "attempts/case_document_oa_01_previous_office_action/attempt_001/artifacts/normalized.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text("第1次审查意见通知书", encoding="utf-8")
            result = module.template_for_mode("case_document", module.load_contract())
            result.update({
                "task_key": "case-document:oa_01:previous_office_action",
                "attempt_id": "attempt_001",
                "task_id": "CN2024000001A",
                "status": "success",
                "method": "local_pdf_ocr",
                "file_path": str(artifact.relative_to(root)),
                "char_count": len("第1次审查意见通知书"),
                "attempts": [
                    {"source": "local_pdf", "status": "success"},
                    {"source": "paddleocr_vl", "status": "success"},
                ],
                "error_code": None,
                "error": None,
                "case_document_role": "previous_office_action",
                "attempt_dir": "attempts/case_document_oa_01_previous_office_action/attempt_001",
                "source_copy_path": str(copied.relative_to(root)),
                "source_copy_sha256": digest,
                "application_number": "CN2024000001A",
                "reply_round_id": "oa_01_reply",
                "notice_round": 1,
                "identity_check": {
                    "status": "passed",
                    "expected_application_number": "CN2024000001A",
                    "observed_application_number": "CN2024000001A",
                    "notice_round_applicability": "required",
                    "expected_notice_round": 1,
                    "observed_notice_round": 1,
                    "evidence": "first office action header",
                },
                "ocr_source": "paddleocr_vl",
            })
            self.assertEqual(
                module.validate_result(
                    result, result["mode"], result["task_key"], "attempt_001",
                    result["file_path"], root,
                ),
                [],
            )

            second_source = root / "reply_rounds/oa_02_reply/inputs/previous_office_action"
            second_source.mkdir(parents=True)
            second_copy = second_source / f"{digest}.pdf"
            second_copy.write_bytes(content)
            second_artifact = root / "attempts/case_document_oa_02_previous_office_action/attempt_001/artifacts/normalized.md"
            second_artifact.parent.mkdir(parents=True)
            second_artifact.write_text("第1次审查意见通知书", encoding="utf-8")
            result.update({
                "task_key": "case-document:oa_02:previous_office_action",
                "attempt_dir": "attempts/case_document_oa_02_previous_office_action/attempt_001",
                "source_copy_path": str(second_copy.relative_to(root)),
                "reply_round_id": "oa_02_reply",
                "notice_round": 2,
                "file_path": str(second_artifact.relative_to(root)),
            })
            result["identity_check"]["expected_notice_round"] = 2
            result["identity_check"]["observed_notice_round"] = 1
            errors = module.validate_result(
                result, result["mode"], result["task_key"], "attempt_001",
                result["file_path"], root,
            )
            self.assertTrue(
                any("identity_check does not match notice_round" in error for error in errors),
                errors,
            )

    def test_case_document_rejects_remote_source_or_duplicate_deepseek_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "reply_rounds/oa_03_reply/inputs/previous_office_action"
            source.mkdir(parents=True)
            content = b"%PDF-1.7\nlocal office action"
            digest = hashlib.sha256(content).hexdigest()
            copied = source / f"{digest}.pdf"
            copied.write_bytes(content)
            result = MODULE.template_for_mode("case_document", MODULE.load_contract())
            result.update({
                "task_key": "case-document:oa_03:previous_office_action",
                "attempt_id": "attempt_001",
                "task_id": "CN2024000001A",
                "status": "partial",
                "method": "local_pdf_ocr",
                "file_path": None,
                "char_count": None,
                "attempts": [
                    {"source": "WebFetch", "status": "failed"},
                    {"source": "deepseek_ocr_2", "status": "failed"},
                    {"source": "deepseek_ocr_2", "status": "failed"},
                ],
                "error_code": "OCR_UNAVAILABLE",
                "error": "redacted",
                "case_document_role": "previous_office_action",
                "source_copy_path": str(copied.relative_to(root)),
                "source_copy_sha256": digest,
                "application_number": "CN2024000001A",
                "notice_round": 3,
                "identity_check": None,
                "ocr_source": "deepseek_ocr_2",
            })
            errors = MODULE.validate_result(
                result, "case_document", result["task_key"], "attempt_001", None, root
            )
            self.assertTrue(any("must stay local" in error for error in errors))
            self.assertTrue(any("at most one" in error for error in errors))

    def test_case_document_non_round_roles_use_explicit_not_applicable_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "reply_rounds/oa_03_reply/inputs/original_claims"
            source.mkdir(parents=True)
            content = b"1. original claim"
            digest = hashlib.sha256(content).hexdigest()
            copied = source / f"{digest}.txt"
            copied.write_bytes(content)
            artifact = root / "attempts/case_document_oa_03_original_claims/attempt_001/artifacts/normalized.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text("原始权利要求", encoding="utf-8")
            result = MODULE.template_for_mode("case_document", MODULE.load_contract())
            result.update({
                "task_key": "case-document:oa_03:original_claims", "attempt_id": "attempt_001",
                "task_id": "CN2024000001A", "status": "success", "method": "local_text",
                "file_path": str(artifact.relative_to(root)), "char_count": len("原始权利要求"),
                "attempts": [{"source": "local_text", "status": "success"}], "error_code": None, "error": None,
                "case_document_role": "original_claims",
                "attempt_dir": "attempts/case_document_oa_03_original_claims/attempt_001",
                "source_copy_path": str(copied.relative_to(root)), "source_copy_sha256": digest,
                "application_number": "CN2024000001A", "reply_round_id": "oa_03_reply", "notice_round": 3,
                "identity_check": {
                    "status": "passed", "expected_application_number": "CN2024000001A",
                    "observed_application_number": "CN2024000001A", "notice_round_applicability": "not_applicable",
                    "expected_notice_round": None, "observed_notice_round": None, "evidence": "local filing header",
                },
                "ocr_source": "native_text",
            })
            self.assertEqual(MODULE.validate_result(result, "case_document", result["task_key"], "attempt_001", result["file_path"], root), [])
            result["identity_check"]["observed_notice_round"] = 3
            self.assertTrue(any("non-round role" in error for error in MODULE.validate_result(result, "case_document", result["task_key"], "attempt_001", result["file_path"], root)))
            result["case_document_role"] = "reference_rejection_decision"
            result["task_key"] = "case-document:oa_03:reference_rejection_decision"
            self.assertTrue(any("role is invalid" in error for error in MODULE.validate_result(result, "case_document", result["task_key"], "attempt_001", result["file_path"], root)))


if __name__ == "__main__":
    unittest.main()
