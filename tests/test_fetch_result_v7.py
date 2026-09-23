"""Contract-7 Fetch keeps acquisition, identity, and public-date evidence separate."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "fetch_result_v7_validator",
    ROOT / ".agents/skills/fetch-document/scripts/validate_fetch_result.py",
)
assert SPEC and SPEC.loader
VALIDATOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VALIDATOR)


class FetchResultV7Test(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="fetch-result-v7-")
        self.addCleanup(self.temp.cleanup)
        self.case = Path(self.temp.name)
        material = b"CN123456789A\n"
        self.material_hash = hashlib.sha256(material).hexdigest()
        self.material_file = f"manual_inputs/materials/{self.material_hash}.txt"
        self._file(self.material_file, material)
        raw = b'{"publication_number":"CN123456789A","publication_date":"2020-01-01"}\n'
        self.raw_file = "attempts/fetch_candidate_cand_1/attempt_001/raw.json"
        self.raw_hash = hashlib.sha256(raw).hexdigest()
        self._file(self.raw_file, raw)
        fulltext = "# CN123456789A\ncomplete text\n".encode()
        self.fulltext_file = "attempts/fetch_candidate_cand_1/attempt_001/fulltext.md"
        self.fulltext_hash = hashlib.sha256(fulltext).hexdigest()
        self._file(self.fulltext_file, fulltext)
        self._file("task_info.json", json.dumps({"prior_art_cutoff_date": "20230101"}).encode())
        self.source = {
            "provenance": "user", "source_material_id": self.material_hash,
            "source_candidate_id": "cand_1", "source_round_id": None,
        }
        self.attempt = {
            "contract_version": 7, "mode": "candidate_document",
            "source": self.source, "purpose": "novelty_search",
            "doc_type": "patent", "doc_id": "CN123456789A",
            "identity_kind": "publication_number",
            "attempt_dir": "attempts/fetch_candidate_cand_1/attempt_001",
            "fulltext_output_file": self.fulltext_file,
        }
        self.state = {
            "contract_version": 7, "task_id": "CN999999999A",
            "coordination": {
                "materials": {self.material_hash: {"path": self.material_file, "sha256": self.material_hash}},
                "candidates": {"cand_1": {"material_id": self.material_hash}},
            },
        }
        evidence = {"path": self.raw_file, "sha256": self.raw_hash, "locator": "/publication_number"}
        self.result = {
            "task_key": "fetch_candidate_cand_1", "attempt_id": "attempt_001",
            "task_id": "CN999999999A", "mode": "candidate_document", "status": "success",
            "method": "existing_file", "file_path": self.fulltext_file,
            "char_count": len(fulltext.decode()), "attempts": [{
                "source": "existing_file", "status": "success",
                "source_copy_path": self.raw_file, "source_copy_sha256": self.raw_hash,
            }],
            "error_code": None, "error": None,
            "fetch_contract_version": 7, "source": self.source,
            "purpose": "novelty_search", "doc_type": "patent", "doc_id": "CN123456789A",
            "identity_kind": "publication_number",
            "identity_check": {
                "status": "verified",
                "observed_identity": {"kind": "publication_number", "value": "CN123456789A"},
                "evidence": evidence,
            },
            "publication_date": "2020-01-01", "publication_date_status": "verified",
            "publication_date_evidence": {**evidence, "locator": "/publication_date"},
            "fulltext_sha256": self.fulltext_hash,
        }

    def _file(self, relative: str, data: bytes) -> None:
        path = self.case / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def validate(self, result: dict | None = None) -> list[str]:
        return VALIDATOR.validate_result(
            self.result if result is None else result, "candidate_document",
            "fetch_candidate_cand_1", "attempt_001", self.fulltext_file,
            self.case, self.case / "attempts/fetch_candidate_cand_1/attempt_001/result.json",
            registered_attempt=self.attempt, workflow_state=self.state,
        )

    def test_valid_identity_and_public_date_are_bound_to_raw_evidence(self) -> None:
        self.assertEqual(self.validate(), [])

    def test_wrong_identity_and_pseudo_evidence_cannot_pass(self) -> None:
        self.result["identity_check"]["observed_identity"]["value"] = "CN123456780A"
        self.result["publication_date_evidence"] = "verified by coordinator"
        errors = self.validate()
        self.assertTrue(any("observed identity" in error for error in errors), errors)
        self.assertTrue(any("typed path/hash/locator" in error for error in errors), errors)

    def test_missing_or_impossible_date_cannot_be_evidence(self) -> None:
        self.result["publication_date"] = "2020-02-30"
        self.assertTrue(any("real calendar date" in error for error in self.validate()))
        self.result["publication_date"] = None
        self.assertTrue(any("real calendar date" in error for error in self.validate()))

    def test_external_evidence_requires_historical_receipt(self) -> None:
        self.result["doc_type"] = self.attempt["doc_type"] = "external"
        self.result["doc_id"] = self.attempt["doc_id"] = "https://example.org/Article"
        self.result["identity_kind"] = self.attempt["identity_kind"] = "url"
        self.result["identity_check"]["observed_identity"] = {"kind": "url", "value": "https://example.org/Article"}
        self.assertTrue(any("historical archive receipt" in error for error in self.validate()))

    def test_doi_punctuation_and_url_case_are_not_erased(self) -> None:
        self.assertFalse(VALIDATOR._v7_identity_equal("doi", "10.1/a-b", "10.1/ab"))
        self.assertTrue(VALIDATOR._v7_identity_equal("doi", "https://doi.org/10.1/A-B", "10.1/a-b"))
        self.assertFalse(VALIDATOR._v7_identity_equal("url", "https://example.org/Article", "https://example.org/article"))


if __name__ == "__main__":
    unittest.main()
