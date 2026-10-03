"""Synthetic outputs through real Reply starters, publication gates and selection.

These tests make no native-runtime or provider-liveness claim.
"""
import copy
import hashlib
import json
import os
import unittest
from pathlib import Path

from tests import test_reply_repair_acceptance as REPAIR
from tests import test_validate_reply_candidate as CANDIDATE_FIXTURE
from tests.test_reply_repair_acceptance import (
    AGENT_RESULT, STARTER, CANDIDATE,
    VALIDATOR, WORKFLOW, write_json,
)
from tests.reply_test_helpers import judge_legal_conclusions


class ReplySemanticAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.h = REPAIR.ReplyRepairAcceptanceTest("runTest")
        self.h.setUp()

    def tearDown(self):
        self.h.tearDown()

    def _bytes(self):
        return {str(path.relative_to(self.h.root)): path.read_bytes()
                for path in self.h.root.rglob("*") if path.is_file()}

    def test_current_prior_oa_adoption_reply_cli_rejects_but_attributed_controls_complete(self):
        # Import after module initialization: this fixture already reuses our
        # Feature/Compare/Judge helpers to construct a real selected chain.
        from tests.test_reply_independent_acceptance import ReplyIndependentAcceptanceTest
        probe = ReplyIndependentAcceptanceTest("runTest")
        probe.setUp()
        self.addCleanup(probe.tearDown)
        reply, baseline = probe._reply_checkpoint(allowable=True)
        h = probe.probe.h
        records = []
        for name, sentence, valid in (
            ("current-adoption", "经复核，维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。", False),
            ("current-object-maintenance", "经复核，先前OA的创造性审查意见予以维持，权利要求1缺乏创造性，应予驳回。", False),
            ("prior-sentence-current-adoption", "先前OA认为：权利要求1缺乏创造性，应予驳回。经复核，维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。", False),
            ("historical-recount", "先前OA认为：权利要求1缺乏创造性，应予驳回。", True),
            ("historical-adoption-recount", "先前OA认为：维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。", True),
            ("applicant-adoption", "申请人认为：维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。", True),
            ("historical-quoted-reassessment", "先前OA认为：“经复核，维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。”", True),
            ("applicant-quoted-reassessment", "申请人认为：“经复核，维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。”", True),
            ("consistent-current", "经复核，不予维持先前OA的创造性审查意见，权利要求1具备创造性，符合授权条件。", True),
        ):
            with self.subTest(case=name):
                text = baseline.replace("综上", sentence + "\n\n综上", 1) if "综上" in baseline else baseline + sentence + "\n"
                for field in ("output_file", "delivery_file"):
                    (h.root / reply[field]).write_text(text)
                h._set_result_hash(reply["task_key"], reply["output_file"])
                root = probe._copy(h.root, "pr19-" + name)
                before = probe._bytes(root)
                state = json.loads(before["workflow_state.json"])
                inputs = {path for task in state["tasks"].values() for attempt in task["attempts"]
                          for path in attempt.get("input_files", []) if isinstance(path, str) and path in before}
                inputs.update(attempt["output_file"] for task in state["tasks"].values()
                              for attempt in task["attempts"] if attempt["status"] == "completed" and attempt.get("output_file") in before)
                frozen = {path: before[path] for path in inputs}
                workspace = probe._cli(root, "validate_workflow_contract.py")
                candidate = probe._candidate(root, reply["task_key"])
                self.assertEqual(workspace.returncode, 0 if valid else 1, workspace.stdout + workspace.stderr)
                self.assertEqual(candidate.returncode, 0 if valid else 1, candidate.stdout + candidate.stderr)
                operations = {"workspace": {"returncode": workspace.returncode, "stdout": workspace.stdout, "stderr": workspace.stderr},
                              "candidate_apply": {"returncode": candidate.returncode, "stdout": candidate.stdout, "stderr": candidate.stderr}}
                if valid:
                    self.assertEqual(json.loads((root / "workflow_state.json").read_text())["reply_rounds"][h.round_id]["status"], "completed")
                    after = probe._cli(root, "validate_workflow_contract.py")
                    self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
                    operations["workspace_after_selection"] = {"returncode": after.returncode, "stdout": after.stdout, "stderr": after.stderr}
                else:
                    self.assertIn("legal verdict contradicts selected Judge", workspace.stdout + candidate.stdout)
                    self.assertEqual(probe._bytes(root), before)
                self.assertTrue(all((root / path).read_bytes() == data for path, data in frozen.items()))
                records.append({"name": name, "expected_valid": valid, "operations": operations,
                                "all_bytes_unchanged_on_rejection": not valid,
                                "state_before_sha256": hashlib.sha256(before["workflow_state.json"]).hexdigest(),
                                "frozen_input_sha256s": {path: hashlib.sha256(data).hexdigest() for path, data in frozen.items()},
                                "frozen_inputs_unchanged": True, "draft_sha256": hashlib.sha256(text.encode()).hexdigest(),
                                "round_status": json.loads((root / "workflow_state.json").read_text())["reply_rounds"][h.round_id]["status"]})
        if directory := os.environ.get("PR19_ADOPTION_EVIDENCE"):
            (Path(directory) / "pr19-current-adoption-reply-cli.json").write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n")

    def _gate(self, context):
        h = self.h
        path = h.root / context["output_file"]
        draft = path.with_name("result.preflight.json")
        output_bytes = path.read_bytes()
        state_bytes = h.state_path.read_bytes()
        state = json.loads(state_bytes)
        state["tasks"][context["task_key"]]["attempts"][0].pop("result_sha256", None)
        draft.write_bytes(output_bytes)
        path.unlink()
        write_json(h.state_path, state)
        stage = context["task_key"].split(":")[0]
        schema = {"reply-feature": "reply_feature_v2", "reply-compare": "reply_compare",
                  "reply-judge": "reply_judge_full"}[stage]
        catalog = AGENT_RESULT._load_catalog()
        try:
            self.assertEqual(CANDIDATE.validate_reply_recheck_attempt_draft(h.root, draft, context["task_key"], "attempt_001"), [])
            AGENT_RESULT._publish_validation(catalog, {"schema": {"$ref": "#/$defs/" + schema}}, h.root,
                {"agent": stage.removeprefix("reply-"), "reply_context": (stage, 3, context.get("doc_id")),
                 "draft_path": draft, "task_key": context["task_key"], "attempt_id": "attempt_001"},
                AGENT_RESULT.SECURITY.read_path(draft, "semantic publication draft"))
        finally:
            draft.unlink()
            path.write_bytes(output_bytes)
            h.state_path.write_bytes(state_bytes)

    def _apply(self, context):
        self._gate(context)
        self.assertEqual(self.h._run_candidate_apply(context["task_key"], self.h._revision()), 0)

    def _reject_mutations(self, context, mutations):
        h = self.h
        path = h.root / context["output_file"]
        original = json.loads(path.read_text())
        for name, mutate in mutations:
            with self.subTest(case=name):
                value = copy.deepcopy(original)
                mutate(value)
                write_json(path, value)
                h._set_result_hash(context["task_key"], context["output_file"])
                before = self._bytes()
                self.assertNotEqual(h._run_candidate_apply(context["task_key"], h._revision()), 0)
                self.assertEqual(self._bytes(), before)
                self.assertEqual((h.root / "task_info.json").read_bytes(), h.root_task_info_bytes)
        write_json(path, original)
        h._set_result_hash(context["task_key"], context["output_file"])

    def _feature(self):
        context = self.h._start_recheck_feature()
        self.h._feature_result(context["output_file"])
        return context

    def _compares(self):
        feature = self._feature()
        self._apply(feature)
        contexts = []
        for doc_id in ("CN112527848A", "CN112699134A"):
            context = STARTER.start_attempt(self.h.state_path, self.h._revision(), "reply-compare", 3, "attempt_001", doc_id)
            self.h._compare_result(context["output_file"], doc_id, feature["output_file"])
            self._apply(context)
            contexts.append(context)
        return feature, contexts

    def _judge(self, *, allowable=False):
        feature, compares = self._compares()
        context = STARTER.start_attempt(self.h.state_path, self.h._revision(), "reply-judge", 3, "attempt_001")
        self.h._judge_result(context["output_file"], feature["output_file"],
            [item["output_file"] for item in compares], self.h._round()["selected_reply_precheck"]["result_file"])
        if allowable:
            path = self.h.root / context["output_file"]
            value = json.loads(path.read_text())
            value.update(judge_legal_conclusions(self.h.fixture.claims, allowable=True,
                doc_ids=["CN112527848A", "CN112699134A"]))
            write_json(path, value)
            self.h._set_result_hash(context["task_key"], context["output_file"])
        return context

    def test_feature_rejects_omission_fabricated_quote_and_out_of_range_anchor(self):
        context = self._feature()
        self._reject_mutations(context, [
            ("omit-current-claim", lambda r: r["atomic_features"].pop()),
            ("fabricated-quote", lambda r: r["atomic_features"][0].update(claim_quote="invented limitation")),
            ("out-of-range-anchor", lambda r: r["atomic_features"][0]["claim_anchor"].update(end=99999)),
        ])
        self._apply(context)

    def test_compare_rejects_missing_F_fabricated_original_and_wrong_source(self):
        feature = self._feature(); self._apply(feature)
        doc_id = "CN112527848A"
        context = STARTER.start_attempt(self.h.state_path, self.h._revision(), "reply-compare", 3, "attempt_001", doc_id)
        self.h._compare_result(context["output_file"], doc_id, feature["output_file"])
        self._reject_mutations(context, [
            ("omit-F", lambda r: r["feature_matrix"].pop()),
            ("invented-original", lambda r: r["feature_matrix"][0].update(evidence_quote="this original passage does not exist")),
            ("wrong-source-hash", lambda r: r.update(selected_fulltext_sha256="0" * 64)),
            ("wrong-source-path", lambda r: r.update(selected_fulltext_file=self.h._selected_fulltext("CN112699134A"))),
        ])
        self._apply(context)

    def test_judge_rejects_missing_law_incomplete_claims_and_false_aggregate(self):
        context = self._judge()
        self._reject_mutations(context, [
            ("missing-law", lambda r: r.pop("office_action_reasoning")),
            ("missing-claim-law", lambda r: r["claim_results"].pop()),
            ("opposite-aggregate", lambda r: r.update(claims_allowable=True, rejection_type="none")),
            ("unselected-law-evidence", lambda r: r["claim_results"][0].update(compare_doc_ids=["CN999999999A"])),
            ("wrong-basis", lambda r: r["common_knowledge_basis_results"][0].update(basis_id="foreign")),
            ("sufficient-without-evidence", lambda r: r["common_knowledge_basis_results"][0].update(evidence_status="sufficient", evidence_files=[])),
        ])
        self._apply(context)

    def test_final_and_actual_reply_reject_selected_judge_opposites(self):
        judge = self._judge(allowable=True); self._apply(judge)
        review = STARTER.start_attempt(self.h.state_path, self.h._revision(), "reply-review", 3, "attempt_001")
        self.h._review_candidate(review["output_file"])
        before = self._bytes()
        self.assertNotEqual(self.h._run_candidate_apply(review["task_key"], self.h._revision()), 0)
        self.assertEqual(self._bytes(), before)
        path = self.h.root / review["output_file"]
        value = json.loads(path.read_text())
        value["outcome"] = "overcome"
        value["reply_plan"][0].update(disposition="overcome", assessment={"kind": VALIDATOR.ASSESSMENT_KINDS["overcome"], "text": "Existing evidence does not support a rejection."})
        write_json(path, value); self.h._set_result_hash(review["task_key"], review["output_file"])
        self.assertEqual(self.h._run_candidate_apply(review["task_key"], self.h._revision()), 0)
        reply = STARTER.start_attempt(self.h.state_path, self.h._revision(), "reply", 3, "attempt_001")
        legal = self.h.fixture.markdown("overcome")
        for name, text in (("opposite-prose", legal + "全部权利要求应当驳回。\n"),
                           ("missing-projection", "申请人意见克服分析\n现有证据不足以维持否定。\n"),
                           ("claim-opposite", legal + "权利要求1应当驳回。\n")):
            with self.subTest(case=name):
                for field in ("output_file", "delivery_file"):
                    (self.h.root / reply[field]).write_text(text)
                self.h._set_result_hash(reply["task_key"], reply["output_file"])
                before = self._bytes()
                self.assertNotEqual(self.h._run_candidate_apply(reply["task_key"], self.h._revision()), 0)
                self.assertEqual(self._bytes(), before)
        for field in ("output_file", "delivery_file"):
            (self.h.root / reply[field]).write_text(legal)
        self.h._set_result_hash(reply["task_key"], reply["output_file"])
        self.assertEqual(self.h._run_candidate_apply(reply["task_key"], self.h._revision()), 0)
        self.assertEqual(WORKFLOW.validate_task_workspace(self.h.root), [])

    def test_catalog_four_business_challenges_accept_and_legacy_challenged_rejects(self):
        catalog = AGENT_RESULT._load_catalog()
        for challenge in ("none", "denied", "evidence_requested", "denied_and_evidence_requested"):
            with self.subTest(challenge=challenge):
                self.assertEqual(AGENT_RESULT._schema_issues(catalog, {
                    "basis_id": "ck-1", "used_in_prior_office_action": True,
                    "challenge_status": challenge, "evidence_status": "sufficient",
                    "evidence_files": ["selected_compare.json"]}, {"$ref": "#/$defs/reply_basis"}), [])
        self.assertTrue(AGENT_RESULT._schema_issues(catalog, {
            "basis_id": "ck-1", "used_in_prior_office_action": True,
            "challenge_status": "challenged", "evidence_status": "needs_review", "evidence_files": []},
            {"$ref": "#/$defs/reply_basis"}))

    def _reset_harness(self):
        self.h.tearDown()
        self.h = REPAIR.ReplyRepairAcceptanceTest("runTest")
        self.h.setUp()

    def _finish(self, outcome):
        review = STARTER.start_attempt(self.h.state_path, self.h._revision(), "reply-review", 3, "attempt_001")
        self.h._review_candidate(review["output_file"])
        path = self.h.root / review["output_file"]
        value = json.loads(path.read_text())
        disposition = "review_note" if outcome == "mixed" else outcome
        value["outcome"] = outcome
        value["reply_plan"][0].update(disposition=disposition,
            assessment={"kind": VALIDATOR.ASSESSMENT_KINDS[disposition], "text": "Selected evidence supports this assessment."})
        write_json(path, value); self.h._set_result_hash(review["task_key"], review["output_file"])
        self.assertEqual(self.h._run_candidate_apply(review["task_key"], self.h._revision()), 0)
        reply = STARTER.start_attempt(self.h.state_path, self.h._revision(), "reply", 3, "attempt_001")
        for field in ("output_file", "delivery_file"):
            (self.h.root / reply[field]).write_text(self.h.fixture.markdown(outcome))
        self.h._set_result_hash(reply["task_key"], reply["output_file"])
        self.assertEqual(self.h._run_candidate_apply(reply["task_key"], self.h._revision()), 0)
        self.assertEqual(WORKFLOW.validate_task_workspace(self.h.root), [])
        self.assertEqual(self.h._round()["status"], "drafted" if outcome == "mixed" else "completed")

    def test_legal_full_negative_mixed_and_overcome_complete_public_selection_chain(self):
        for outcome in ("negative", "mixed", "overcome"):
            with self.subTest(outcome=outcome):
                if outcome != "negative":
                    self._reset_harness()
                judge = self._judge(allowable=outcome == "overcome")
                self._apply(judge)
                self._finish(outcome)

    def test_all_four_challenges_pass_full_publisher_business_and_candidate_routes(self):
        for index, challenge in enumerate(("none", "denied", "evidence_requested", "denied_and_evidence_requested")):
            with self.subTest(challenge=challenge):
                if index:
                    self._reset_harness()
                h = self.h
                original = h._precheck_candidate
                def precheck(result_file):
                    original(result_file)
                    path = h.root / result_file
                    value = json.loads(path.read_text())
                    value["points"][0]["challenge_status"] = challenge
                    write_json(path, value)
                    h._set_result_hash("reply-review-precheck:oa_03", result_file)
                h._precheck_candidate = precheck
                judge = self._judge()
                path = h.root / judge["output_file"]
                value = json.loads(path.read_text())
                row = value["common_knowledge_basis_results"][0]
                row.update(challenge_status=challenge, evidence_status="presumed_established" if challenge == "none" else "sufficient",
                    evidence_files=[] if challenge == "none" else value["compare_result_files"])
                write_json(path, value); h._set_result_hash(judge["task_key"], judge["output_file"])
                self._apply(judge)
                errors = []
                VALIDATOR.validate_reply_rounds(h.root, json.loads(h.state_path.read_text()), errors)
                self.assertEqual(errors, [])

    def test_prior_selected_amended_claims_reuse_is_hash_bound_and_same_case(self):
        h = self.h
        state = json.loads(h.state_path.read_text())
        state["reply_rounds"]["oa_04_reply"] = {"notice_round": 4, "application_number": "CN2024000001A"}
        pointer = state["reply_rounds"][h.round_id]["selected_case_documents"]["amended_claims"]
        origin = {field: pointer[field] for field in ("task_key", "attempt_id", "result_file", "result_sha256", "file_path", "file_sha256")}
        origin.update(reply_round_id=h.round_id, source_role="amended_claims")
        manifest = {"inputs": [{"role": "current_claims", "source_sha256": pointer["file_sha256"], "verified_case_document": origin}]}
        errors = []
        VALIDATOR.validate_current_claims_origin(h.root, state, "oa_04_reply", manifest, errors)
        self.assertEqual(errors, [])
        for field, value in (("result_sha256", "0" * 64), ("source_role", "original_claims"), ("attempt_id", "attempt_099")):
            with self.subTest(field=field):
                bad = copy.deepcopy(manifest)
                bad["inputs"][0]["verified_case_document"][field] = value
                errors = []
                before = self._bytes()
                VALIDATOR.validate_current_claims_origin(h.root, state, "oa_04_reply", bad, errors)
                self.assertTrue(errors)
                self.assertEqual(self._bytes(), before)
        state["reply_rounds"]["oa_04_reply"]["application_number"] = "CN2024999999A"
        errors = []
        VALIDATOR.validate_current_claims_origin(h.root, state, "oa_04_reply", manifest, errors)
        self.assertTrue(errors)

    def test_new_judge_only_reuse_rejects_bare_feature_and_fabricated_root_quote(self):
        for case in ("bare-feature", "fabricated-compare-quote"):
            with self.subTest(case=case):
                fixture, compare_path = CANDIDATE_FIXTURE.make_judge_only_fixture([
                    {"feature_id": "F1", "match_status": "full"}, {"feature_id": "F2", "match_status": "full"}])
                try:
                    feature_path = fixture.root / "attempts/feature/attempt_001/result.json"
                    judge_path = fixture.root / "attempts/reply_judge_oa_03/attempt_001/result.json"
                    if case == "bare-feature":
                        value = json.loads(feature_path.read_text())
                        value["atomic_features"] = [{"id": "F1", "source_claim": 1, "translation_variants_en": ["device", "apparatus"]},
                            {"id": "F2", "source_claim": 1, "translation_variants_en": ["device", "apparatus"]}]
                        write_json(feature_path, value)
                    else:
                        value = json.loads(compare_path.read_text())
                        value["feature_matrix"][0]["evidence_quote"] = "invented original paragraph"
                        write_json(compare_path, value)
                    judge = json.loads(judge_path.read_text())
                    judge["feature_result_sha256"] = REPAIR.sha(feature_path)
                    judge["compare_result_sha256s"] = [REPAIR.sha(compare_path)]
                    write_json(judge_path, judge)
                    fixture.save_state()
                    state_path = fixture.root / "workflow_state.json"
                    before = {str(p.relative_to(fixture.root)): p.read_bytes() for p in fixture.root.rglob("*") if p.is_file()}
                    result = CANDIDATE_FIXTURE.call_candidate_apply(fixture.root)
                    self.assertNotEqual(result, 0)
                    self.assertEqual({str(p.relative_to(fixture.root)): p.read_bytes() for p in fixture.root.rglob("*") if p.is_file()}, before)
                finally:
                    fixture.tearDown()


if __name__ == "__main__":
    unittest.main()
