"""Duplicate publications retain occurrence evidence and one-document coverage."""
from __future__ import annotations

import copy
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


WF = load("compare_identity_validator", ROOT / "scripts/validate_workflow_contract.py")
FIXTURE = load("compare_identity_acceptance", ROOT / "tests/test_coordinator_v7_acceptance.py")


class CompareIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/private/tmp")
        self.root = Path(self.temp.name)
        (self.root / "task_info.json").write_text(json.dumps({"prior_art_cutoff_date": "20240101"}))
        self.state = {"tasks": {}}
        self.records = []

    def tearDown(self):
        self.temp.cleanup()

    def add(self, doc_id="CN100A", *, kind="publication_number", legacy=False, verified=True, date="20200101", statuses=("full", "missing"), purpose="document_review"):
        index = len(self.records)
        fk, ck = f"fetch_{index}", f"compare_{index}"
        fp, cp = f"{fk}.json", f"{ck}.json"
        fetched = {"task_key": fk, "attempt_id": "attempt_001", "mode": "comparative_docs" if legacy else "candidate_document", "status": "success", "doc_id": doc_id, "doc_type": "patent" if kind == "publication_number" else "paper", "publication_date": date, "purpose": purpose}
        if legacy:
            fetched.update(input_origin="user_publication_id", attempts=[{"source": "google_patents", "status": "success", "identity_match": verified, "source_url": f"https://patents.google.com/patent/{doc_id}/en"}])
        else:
            fetched.update(identity_kind=kind, identity_check={"status": "verified" if verified else "unverified"}, publication_date_status="verified")
        (self.root / fp).write_text(json.dumps(fetched))
        digest = WF.sha256_file(self.root / fp)
        self.state["tasks"][fk] = {"agent": "fetch", "status": "completed", "selected_attempt": "attempt_001", "attempts": [{"attempt_id": "attempt_001", "status": "completed", "output_file": fp, "result_sha256": digest}]}
        compare = {"task_key": ck, "attempt_id": "attempt_001", "doc_id": doc_id, "selected_fulltext_file": f"text_{index}.md", "selected_fulltext_sha256": "a" * 64, "source": {"provenance": "user" if index == 0 else "material_citation", "source_candidate_id": f"candidate_{index}"}, "purpose": purpose, "feature_matrix": [{"feature_id": f"F{number + 1}", "match_status": status} for number, status in enumerate(statuses)]}
        (self.root / cp).write_text(json.dumps(compare))
        compare_hash = WF.sha256_file(self.root / cp)
        self.state["tasks"][ck] = {"agent": "compare", "source_fetch_task_key": fk, "status": "completed", "selected_attempt": "attempt_001", "attempts": [{"attempt_id": "attempt_001", "status": "completed", "output_file": cp, "result_sha256": compare_hash}]}
        self.records.append((compare, cp, compare_hash))
        return cp

    def groups(self):
        return WF.GAP.V7.compare_document_groups(self.root, self.state, self.records)

    def resolution(self, groups, chosen=0):
        group = groups[0]
        compare, path, _hash = self.records[chosen]
        statuses = {row["feature_id"]: row["match_status"] for row in compare["feature_matrix"]}
        conflict_ids = [fid for fid in statuses if len({next(row["match_status"] for row in record[0]["feature_matrix"] if row["feature_id"] == fid) for record in self.records}) > 1]
        return {"compare_document_groups": groups, "compare_identity_resolutions": [{"doc_id": group["doc_id"], "compare_result_file": path, "rationale": "Reviewed every occurrence and chose the complete matrix supported by its citations.", "conflicts": [{"feature_id": fid, "selected_match_status": statuses[fid], "rationale": "The chosen occurrence's quoted passage supports this status; the other interpretation omits the claim constraint."} for fid in conflict_ids]}]}

    def test_mixed_legacy_v7_groups_all_provenance(self):
        self.add(legacy=True)
        self.add()
        groups = self.groups()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["identity"], {"kind": "publication_number", "value": "CN100A"})
        self.assertEqual([item["source"]["provenance"] for item in groups[0]["occurrences"]], ["user", "material_citation"])
        errors = []
        resolved = WF.validate_compare_identity_resolution(self.resolution(groups), self.records, groups, errors, "Judge")
        self.assertEqual(errors, [])
        self.assertEqual(len(resolved), 1)
        self.assertEqual(len(groups[0]["occurrences"]), 2)

    def test_legacy_unique_judge_does_not_require_new_group_fields(self):
        self.add(legacy=True)
        errors = []
        resolved = WF.validate_compare_identity_resolution({}, self.records, self.groups(), errors, "legacy Judge")
        self.assertEqual(errors, [])
        self.assertEqual(resolved, self.records)

    def test_kind_codes_are_distinct_and_unverified_duplicate_is_rejected(self):
        self.add("CN100A")
        self.add("CN100B")
        self.assertEqual(len(self.groups()), 2)
        self.add("CN100A", verified=False)
        with self.assertRaisesRegex(ValueError, "lacks one verified"):
            self.groups()

    def test_doi_case_and_prefix_normalization_keeps_all_original_ids(self):
        self.add("http://dx.doi.org/10.1000/ABC", kind="doi")
        self.add("doi: 10.1000/abc", kind="doi")
        groups = self.groups()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["identity"], {"kind": "doi", "value": "10.1000/abc"})
        self.assertEqual([row["doc_id"] for row in groups[0]["occurrences"]], ["http://dx.doi.org/10.1000/ABC", "doi: 10.1000/abc"])

    def test_conflicts_require_checked_rationale_and_do_not_union(self):
        self.add(statuses=("full", "missing"))
        self.add(statuses=("missing", "full"))
        groups = self.groups()
        payload = self.resolution(groups)
        errors = []
        resolved = WF.validate_compare_identity_resolution(payload, self.records, groups, errors, "Judge")
        self.assertEqual(errors, [])
        self.assertEqual([row["match_status"] for row in resolved[0][0]["feature_matrix"]], ["full", "missing"])
        payload["compare_identity_resolutions"][0]["conflicts"] = []
        WF.validate_compare_identity_resolution(payload, self.records, groups, errors, "Judge")
        self.assertTrue(any("every differing feature" in error for error in errors))
        payload = self.resolution(groups)
        payload["compare_identity_resolutions"][0]["conflicts"][1]["selected_match_status"] = "full"
        errors = []
        WF.validate_compare_identity_resolution(payload, self.records, groups, errors, "Judge")
        self.assertTrue(any("chosen entire matrix" in error for error in errors))

    def test_groups_cannot_drop_occurrence_or_upgrade_date_from_other_source(self):
        self.add(date="20250101")
        self.add(date="20200101", purpose="novelty_search")
        groups = self.groups()
        self.assertFalse(groups[0]["occurrences"][0]["eligible_prior_art"])
        self.assertTrue(groups[0]["occurrences"][1]["eligible_prior_art"])
        payload = self.resolution(groups)
        payload["compare_document_groups"] = copy.deepcopy(groups)
        payload["compare_document_groups"][0]["occurrences"].pop()
        errors = []
        WF.validate_compare_identity_resolution(payload, self.records, groups, errors, "Judge")
        self.assertTrue(any("all selected Compare occurrences" in error for error in errors))

    def judge_errors(self, groups, *, novelty=False):
        info = {"publication_number": "TARGET", "claims": [{"claim_number": 1}]}
        feature = {"atomic_features": [{"id": "F1"}, {"id": "F2"}], "claim_feature_sets": [{"claim_number": 1, "necessary_feature_ids": ["F1", "F2"]}]}
        payload = self.resolution(groups)
        payload.update(task_id="TARGET", task_info_file="task_info.json", task_info_sha256="a" * 64, claims_sha256=WF.sha256_json(info["claims"]), feature_result_file="feature.json", feature_result_sha256="a" * 64, compare_result_files=[path for _compare, path, _hash in self.records], compare_result_sha256s=[digest for _compare, _path, digest in self.records], claims_allowable=not novelty, rejection_type="novelty" if novelty else "none", closest_prior_art_id=groups[0]["doc_id"] if novelty else None, secondary_prior_art_ids=[], missing_features=[] if novelty else ["F2"], common_knowledge_evidence=[], claim_results=[{"claim_number": 1, "claims_allowable": not novelty, "rejection_type": "novelty" if novelty else "none", "missing_features": [] if novelty else ["F2"], "compare_doc_ids": [groups[0]["doc_id"]]}])
        errors = []
        WF.validate_judge_result(self.root / "judge.json", payload, errors, info, feature, self.records, selected_feature_path="feature.json", selected_feature_sha256="a" * 64, expected_compare_document_groups=groups, eligible_prior_art_doc_ids={groups[0]["doc_id"]})
        return errors

    def test_judge_rejects_novelty_from_union_of_duplicate_matrices(self):
        self.add(statuses=("full", "missing"))
        self.add(statuses=("missing", "full"))
        self.assertTrue(any("one Compare covering all necessary" in error for error in self.judge_errors(self.groups(), novelty=True)))

    def test_judge_uses_chosen_occurrence_temporal_eligibility(self):
        self.add(date="20250101")
        self.add(date="20200101", purpose="novelty_search")
        self.assertTrue(any("undated or ineligible" in error for error in self.judge_errors(self.groups())))

    def test_dispatch_rejects_tampered_frozen_identity_group(self):
        self.add(legacy=True)
        self.add()
        bindings = [{"kind": "compare", "task_key": compare["task_key"], "attempt_id": "attempt_001", "path": path, "sha256": digest} for compare, path, digest in self.records]
        attempt = {"input_files": [item["path"] for item in bindings], "selected_inputs": bindings, "role_io": {"compare_document_groups": self.groups()}}
        WF.GAP.V7.validate_frozen_io(self.root, self.state, attempt)
        attempt["role_io"]["compare_document_groups"][0]["occurrences"].pop()
        with self.assertRaisesRegex(ValueError, "frozen compare_document_groups"):
            WF.GAP.V7.validate_frozen_io(self.root, self.state, attempt)


class DuplicateIdentityAcceptanceTest(unittest.TestCase):
    def test_unique_publication_judge_prefills_groups_and_passes_check_and_accept(self):
        fixture = FIXTURE.CoordinatorV7AcceptanceTest("runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        selected = fixture.install_legacy_selected_review_basis()["CN115034454A"]
        candidate = fixture.register_and_resolve_legacy_fetch_candidate("CN115034454A", selected)
        dispatch = fixture.start_compare_from_selected_fetch("CN115034454A", candidate, selected["task_key"])["dispatch"]
        fixture.publish_legacy_fetch_compare("CN115034454A", candidate, selected, dispatch)
        original_prepare = fixture.run_prepare_result

        def check_mechanical_groups(task_key, attempt_id, mode):
            if task_key == "judge" and mode == "publish":
                attempt = next(item for item in fixture.read_state()["tasks"]["judge"]["attempts"] if item["attempt_id"] == attempt_id)
                draft_path = fixture.case / attempt["attempt_dir"] / "result.preflight.json"
                draft = json.loads(draft_path.read_text())
                groups = draft["compare_document_groups"]
                self.assertEqual(len(groups), 1)
                self.assertEqual(len(groups[0]["occurrences"]), 1)
                self.assertEqual(groups, attempt["role_io"]["compare_document_groups"])
                self.assertEqual(draft["compare_identity_resolutions"], [])
                self.assertEqual(WF.validate_judge_attempt_draft(fixture.case, draft_path), [])
            return original_prepare(task_key, attempt_id, mode)

        fixture.run_prepare_result = check_mechanical_groups
        judge = fixture.publish_selected_judge()
        self.assertEqual(judge["accepted"]["status"], "accepted")
        self.assertEqual(judge["result"]["compare_identity_resolutions"], [])

    def test_direct_legacy_and_imported_publication_reach_judge_and_report(self):
        fixture = FIXTURE.CoordinatorV7AcceptanceTest("runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        selected = fixture.install_legacy_selected_review_basis()["CN115034454A"]
        direct = fixture.register_and_resolve_legacy_fetch_candidate("CN115034454A", selected)
        dispatch = fixture.start_compare_from_selected_fetch("CN115034454A", direct, selected["task_key"])["dispatch"]
        fixture.publish_legacy_fetch_compare("CN115034454A", direct, selected, dispatch)
        material_id, state = fixture.register_report_material()
        cited = next(key for key, value in state["coordination"]["candidates"].items() if value["material_id"] == material_id and value["observed_identity"] == {"kind": "publication_number", "value": "CN115034454A"})
        fetch = fixture.run_action("start", {"agent": "fetch", "candidate_id": cited, "purpose": "document_review", "executor": {"mode": "coordinator", "execution_id": "duplicate-cited-fetch"}})["dispatch"]
        receipt = fixture.write_candidate_fetch_receipt(fetch["task_key"], fetch["attempt_id"])
        fixture.run_action("accept", {"task_key": fetch["task_key"], "attempt_id": fetch["attempt_id"]})
        fixture.run_action("intervene", {"kind": "resolve_identity", "candidate_id": cited, "reason": "Selected Fetch verifies publication and public date.", "verification": {"status": "verified", "resolved_identity": {"kind": "publication_number", "value": "CN115034454A"}, "publication_date_status": "verified", "publication_date": receipt["publication_date"], "evidence_path": fetch["output_file"], "evidence_sha256": FIXTURE._sha((fixture.case / fetch["output_file"]).read_bytes()), "source": "selected Fetch", "observed_at": "2026-10-01T00:00:00Z"}})
        selected_cited = {"task_key": fetch["task_key"], "result_file": fetch["output_file"], "fulltext_file": receipt["file_path"], "fulltext_sha256": FIXTURE._sha((fixture.case / receipt["file_path"]).read_bytes()), "fetch_result": receipt}
        compare = fixture.start_compare_from_selected_fetch("CN115034454A", cited, fetch["task_key"])["dispatch"]
        fixture.publish_legacy_fetch_compare("CN115034454A", cited, selected_cited, compare)
        raw_outputs = [task["attempts"][-1]["output_file"] for task in fixture.read_state()["tasks"].values() if task.get("agent") == "compare"]
        originals = {path: (fixture.case / path).read_bytes() for path in raw_outputs}
        original_prepare = fixture.run_prepare_result

        def prepare_with_resolution(task_key, attempt_id, mode):
            if task_key == "judge" and mode == "publish":
                state = fixture.read_state()
                attempt = next(item for item in state["tasks"]["judge"]["attempts"] if item["attempt_id"] == attempt_id)
                draft_path = fixture.case / attempt["attempt_dir"] / "result.preflight.json"
                draft = json.loads(draft_path.read_text())
                groups = draft["compare_document_groups"]
                self.assertEqual(len(groups), 1)
                self.assertEqual(len(groups[0]["occurrences"]), 2)
                self.assertEqual([item["source"]["provenance"] for item in groups[0]["occurrences"]], ["user", "material_citation"])
                self.assertEqual(draft["compare_result_files"], raw_outputs)
                # The donor analyses are identical, so no feature conflicts.
                draft["compare_identity_resolutions"] = [{"doc_id": "CN115034454A", "compare_result_file": raw_outputs[0], "rationale": "Both complete matrices agree; direct and imported citations retain separate provenance.", "conflicts": []}]
                draft_path.write_text(json.dumps(draft, ensure_ascii=False, indent=2) + "\n")
            return original_prepare(task_key, attempt_id, mode)

        fixture.run_prepare_result = prepare_with_resolution
        judge = fixture.publish_selected_judge()
        self.assertEqual(len(judge["result"]["compare_result_files"]), 2)
        report = fixture.complete_selected_report()
        self.assertEqual(report["accepted"]["status"], "accepted")
        report_manifest = json.loads((fixture.case / report["dispatch"]["manifest_file"]).read_text())
        self.assertEqual(report_manifest["compare_document_groups"], judge["result"]["compare_document_groups"])
        self.assertEqual(report_manifest["compare_identity_resolutions"], judge["result"]["compare_identity_resolutions"])
        evidence_paths = {item["path"] for item in report_manifest["selected_evidence_manifest"]}
        self.assertTrue(set(raw_outputs) <= evidence_paths)
        for path, payload in originals.items():
            self.assertEqual((fixture.case / path).read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
