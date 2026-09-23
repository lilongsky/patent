import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "material_intake_test_module", ROOT / "scripts" / "material_intake.py"
)
assert SPEC and SPEC.loader
MATERIAL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MATERIAL)


class MaterialIntakeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="material-intake-")
        self.base = Path(self.temp.name)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.case = self.workspace / "CN116541649A"
        self.case.mkdir()
        (self.case / "workflow_state.json").write_text("{}", encoding="utf-8")
        self.patch = patch.object(MATERIAL, "WORKSPACE", self.workspace.resolve())
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.temp.cleanup()

    def source(self, name: str, data: bytes) -> Path:
        path = self.base / name
        path.write_bytes(data)
        return path

    def test_exact_file_bytes_hash_and_purposes_are_immutable_and_multivalued(self):
        original = b"%PDF-1.7\r\nraw\x00pdf"
        source = self.source("reference.pdf", original)
        first = MATERIAL.prepare_material(
            self.case,
            source,
            purposes=["document_review"],
        )
        second = MATERIAL.prepare_material(
            self.case,
            source,
            purposes=["novelty_search", "gap_search"],
        )
        digest = hashlib.sha256(original).hexdigest()
        stored = self.case / first["material"]["path"]
        self.assertEqual(stored.read_bytes(), original)
        self.assertEqual(first["material"]["material_id"], digest)
        self.assertEqual(first["material"]["sha256"], digest)
        self.assertEqual(first["status"], "imported")
        self.assertEqual(second["status"], "reused")

        state = {"coordination": {"materials": {}, "candidates": {}, "obligations": {}}}
        state = MATERIAL.register_material(state, first["material"])
        state = MATERIAL.register_material(state, second["material"])
        self.assertEqual(
            state["coordination"]["materials"][digest]["purposes"],
            ["document_review", "novelty_search", "gap_search"],
        )
        self.assertEqual(first["candidate_records"], [])
        self.assertEqual(first["obligation_records"][0]["action"], "review")
        self.assertEqual(first["obligation_records"][0]["status"], "required")

    def test_exact_reference_becomes_content_addressed_candidate(self):
        reference = "CN115034454A"
        result = MATERIAL.prepare_material(
            self.case,
            reference,
            purposes=["novelty_search", "document_review"],
            requested_actions=["fetch", "compare"],
            required_by="user_explicit_all",
        )
        candidate = result["candidate_records"][0]
        self.assertEqual(candidate["observed_identity"], {"kind": "publication_number", "value": reference})
        self.assertEqual(candidate["disposition"], "proceed")
        self.assertEqual(candidate["identity_resolution"]["status"], "unverified")
        self.assertEqual(candidate["provenance"], "user")
        self.assertEqual(result["obligation_records"], [
            {
                "obligation_id": f"obl_{candidate['candidate_id']}_fetch",
                "material_id": candidate["material_id"],
                "candidate_id": candidate["candidate_id"],
                "action": "fetch",
                "status": "required",
                "required_by": "user_explicit_all",
            },
            {
                "obligation_id": f"obl_{candidate['candidate_id']}_compare",
                "material_id": candidate["material_id"],
                "candidate_id": candidate["candidate_id"],
                "action": "compare",
                "status": "required",
                "required_by": "user_explicit_all",
            },
        ])
        path = self.case / result["material"]["path"]
        self.assertEqual(path.read_bytes(), reference.encode("utf-8"))
        MATERIAL.validate_candidate_source_bytes(path.read_bytes(), candidate)

    def test_title_only_reference_is_a_single_unresolved_resolution_obligation(self):
        result = MATERIAL.prepare_material(
            self.case,
            "Chen et al. 2022, A city carbon accounting method",
            doc_type_hint="paper",
            requested_actions=["fetch", "compare"],
            required_by="user_explicit_all",
        )
        candidate = result["candidate_records"][0]
        self.assertEqual(candidate["candidate_kind"], "title")
        self.assertEqual(candidate["doc_type_hint"], "paper")
        self.assertEqual(candidate["disposition"], "unresolved")
        actions = {(item["action"], item["status"], item["required_by"]) for item in result["obligation_records"]}
        self.assertIn(("resolve", "required", "coordinator_judgment"), actions)
        self.assertIn(("fetch", "blocked", "user_explicit_all"), actions)
        self.assertIn(("compare", "blocked", "user_explicit_all"), actions)

    def test_real_report_preserves_ambiguous_ids_title_rows_locations_and_unresolved_leads(self):
        report = ROOT / "tests" / "fixtures" / "material-intake-report.md"
        result = MATERIAL.prepare_material(
            self.case,
            report,
            target_publication_number="CN116541649A",
            requested_actions=["fetch", "compare"],
            required_by="user_explicit_all",
        )
        original = report.read_bytes()
        stored = self.case / result["material"]["path"]
        self.assertEqual(stored.read_bytes(), original)
        candidates = result["candidate_records"]
        self.assertTrue(candidates)
        self.assertTrue(all(item["reason"] and item["disposition"] for item in candidates))
        for candidate in candidates:
            MATERIAL.validate_candidate_source_bytes(original, candidate)
            self.assertEqual(candidate["identity_resolution"]["status"], "unverified")
            self.assertEqual(candidate["provenance"], "material_citation")
            self.assertEqual(candidate["required_by"], "user_explicit_all")
            self.assertTrue(candidate["source_span"]["start_line"] > 1)

        observations = {
            (item["observed_identity"]["kind"], item["observed_identity"]["value"]): item
            for item in candidates
        }
        ambiguous = observations[("ambiguous_publication_bundle", "CN115659845A/B")]
        self.assertEqual(ambiguous["disposition"], "unresolved")
        self.assertIn("multiple kind codes", ambiguous["reason"])
        self.assertIn(("publication_number", "CN115034454A"), observations)
        self.assertIn(("publication_number", "CN114169714A"), observations)
        self.assertNotIn(("publication_number", "CN116541649A"), observations)

        citation_rows = [item for item in candidates if item["candidate_kind"] == "citation_text"]
        self.assertEqual(
            {item["bibliographic_hint"]["row_label"] for item in citation_rows},
            {"D3", "D4", "D5", "D6", "D7", "D8", "D9", "D11"},
        )
        self.assertTrue(all(item.get("doc_type_hint") == "paper" for item in citation_rows))
        github = next(item for item in candidates if item["candidate_kind"] == "url_resolution")
        self.assertEqual(github["observed_identity"]["value"], "kelechiu/Predicting-Energy-Consumption-and-Carbon-Emissions-using-Machine-Learning")
        self.assertNotIn("https://", github["observed_identity"]["value"])
        self.assertTrue(any(item["candidate_kind"] == "unresolved_source_mention" for item in candidates))
        self.assertIn("not_exhaustive", result["material"]["extraction_scope"])

        by_candidate_action = {
            (item["candidate_id"], item["action"]): item
            for item in result["obligation_records"]
            if item.get("candidate_id") is not None
        }
        for candidate in candidates:
            for action in ("fetch", "compare"):
                obligation = by_candidate_action[(candidate["candidate_id"], action)]
                self.assertEqual(obligation["required_by"], "user_explicit_all")
                self.assertIn(obligation["status"], {"required", "blocked"})
        self.assertEqual(by_candidate_action[(ambiguous["candidate_id"], "fetch")]["status"], "blocked")
        self.assertEqual(by_candidate_action[(ambiguous["candidate_id"], "compare")]["status"], "blocked")

    def test_disposition_changes_do_not_settle_explicit_action_obligations(self):
        prepared = MATERIAL.prepare_material(
            self.case,
            "CN115034454A",
            requested_actions=["fetch", "compare"],
            required_by="user_explicit_all",
        )
        state = {"coordination": {"materials": {}, "candidates": {}, "obligations": {}}}
        state = MATERIAL.register_material(state, prepared["material"])
        state = MATERIAL.register_candidate(state, prepared["candidate_records"][0])
        before = state["coordination"]["obligations"].copy()
        changed = MATERIAL.set_candidate_disposition(
            state,
            prepared["candidate_records"][0]["candidate_id"],
            "out_of_scope",
            "operator excluded this candidate",
        )
        self.assertEqual(state["coordination"]["candidates"][prepared["candidate_records"][0]["candidate_id"]]["disposition"], "proceed")
        self.assertEqual(changed["coordination"]["obligations"], before)
        self.assertEqual(changed["coordination"]["obligations"][f"obl_{prepared['candidate_records'][0]['candidate_id']}_fetch"]["required_by"], "user_explicit_all")

    def test_pdf_filename_is_not_used_as_identity_and_creates_review_obligation(self):
        source = self.source("CN115034454A-claimed.pdf", b"%PDF-1.7\nopaque")
        result = MATERIAL.prepare_material(self.case, source)
        self.assertEqual(result["candidate_records"], [])
        self.assertEqual(result["obligation_records"][0]["action"], "review")
        self.assertIn("inspect this exact material", result["obligation_records"][0]["reason"])

    def test_span_validator_rejects_a_changed_quote(self):
        result = MATERIAL.prepare_material(self.case, "CN115034454A")
        candidate = result["candidate_records"][0]
        candidate["quote"] = "CN115034454B"
        with self.assertRaisesRegex(ValueError, "quote does not match"):
            MATERIAL.validate_candidate_source_bytes(
                (self.case / result["material"]["path"]).read_bytes(), candidate
            )

    def test_url_deduplication_preserves_case_sensitive_path_and_query(self):
        text = (
            "https://EXAMPLE.com/Case?Mode=A "
            "https://example.com/case?Mode=A "
            "https://example.com/Case?mode=A "
            "https://example.com/Case?Mode=A"
        )
        candidates = MATERIAL.extract_candidates(text, "a" * 64, "text/plain")
        self.assertEqual(len(candidates), 4)
        self.assertEqual([item["disposition"] for item in candidates], [
            "proceed", "proceed", "proceed", "duplicate",
        ])

    def test_normalized_artifact_candidates_keep_original_material_identity(self):
        original = b"%PDF-1.7\nopaque source bytes"
        source = self.source("paper.pdf", original)
        prepared = MATERIAL.prepare_material(self.case, source, purposes=["document_review"])
        material = dict(prepared["material"])
        normalized = "Title: Local paper without DOI\nCN115034454A appears in this text.\n"
        normalized_bytes = normalized.encode("utf-8")
        normalized_digest = hashlib.sha256(normalized_bytes).hexdigest()
        normalized_path = f"attempts/fetch_normalize/attempt_001/fulltext.md"
        material["normalization"] = {
            "status": "completed",
            "normalized_file": normalized_path,
            "normalized_sha256": normalized_digest,
        }

        extracted = MATERIAL.extract_normalized_candidates(
            material,
            normalized,
            normalized_path=normalized_path,
            normalized_sha256=normalized_digest,
            requested_actions=["fetch", "compare"],
            required_by="user_explicit_all",
        )
        candidate = extracted["candidate_records"][0]
        self.assertEqual(candidate["material_id"], material["material_id"])
        self.assertEqual(candidate["source_artifact"], {
            "kind": "material_normalization",
            "path": normalized_path,
            "sha256": normalized_digest,
        })
        self.assertEqual(candidate["observed_identity"], {"kind": "publication_number", "value": "CN115034454A"})
        MATERIAL.validate_candidate_source_bytes(normalized_bytes, candidate)
        with self.assertRaisesRegex(ValueError, "normalized source artifact"):
            MATERIAL.validate_candidate_source_bytes(original, candidate)
        stale_material = dict(material)
        stale_material["normalization"] = dict(material["normalization"], normalized_sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "completed registered normalization receipt"):
            MATERIAL.extract_normalized_candidates(
                stale_material,
                normalized,
                normalized_path=normalized_path,
                normalized_sha256=normalized_digest,
            )


if __name__ == "__main__":
    unittest.main()
