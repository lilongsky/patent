"""Independent findings through real candidate and workspace CLI gates.

Business outputs are controlled fixtures, with no native-runtime claim.
"""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests import test_reply_repair_acceptance as REPAIR
from tests import test_validate_reply_candidate as FIXTURE
from tests import test_reply_semantic_acceptance as SEMANTIC


ROOT = Path(__file__).resolve().parents[1]


class ReplyIndependentAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.probe = SEMANTIC.ReplySemanticAcceptanceTest("runTest")
        self.probe.setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.checkout = Path(self.temp.name) / "checkout"
        shutil.copytree(ROOT / "scripts", self.checkout / "scripts")
        shutil.copytree(ROOT / ".agents", self.checkout / ".agents")
        shutil.copytree(ROOT / ".codex/result-templates", self.checkout / ".codex/result-templates")
        shutil.copytree(ROOT / ".codex/agents", self.checkout / ".codex/agents")

    def tearDown(self):
        self.probe.tearDown()
        self.temp.cleanup()

    def _cli(self, root, script, *args):
        script_root = ROOT if script == "validate_workflow_contract.py" else self.checkout
        result = subprocess.run(
            [sys.executable, str(script_root / "scripts" / script), "--task", str(root), *map(str, args)],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        return result

    def _copy(self, source, name):
        root = self.checkout / "workspace" / name
        shutil.copytree(source, root)
        return root

    @staticmethod
    def _bytes(root):
        return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}

    def _candidate(self, root, key):
        state = json.loads((root / "workflow_state.json").read_text())
        return self._cli(root, "validate_reply_candidate.py", "--candidate-task-key", key,
                         "--candidate-attempt-id", "attempt_001", "--apply", "--expected-revision", state["revision"])

    def _reply_checkpoint(self, *, allowable=False):
        h = self.probe.h
        with contextlib.redirect_stdout(io.StringIO()):
            judge = self.probe._judge(allowable=allowable)
            self.probe._apply(judge)
            review = REPAIR.STARTER.start_attempt(h.state_path, h._revision(), "reply-review", 3, "attempt_001")
            h._review_candidate(review["output_file"])
            if allowable:
                path = h.root / review["output_file"]
                value = json.loads(path.read_text())
                value["outcome"] = "overcome"
                value["reply_plan"][0].update(disposition="overcome", assessment={
                    "kind": REPAIR.VALIDATOR.ASSESSMENT_KINDS["overcome"], "text": "Existing evidence does not support a rejection."})
                REPAIR.write_json(path, value)
                h._set_result_hash(review["task_key"], review["output_file"])
            self.assertEqual(h._run_candidate_apply(review["task_key"], h._revision()), 0)
            reply = REPAIR.STARTER.start_attempt(h.state_path, h._revision(), "reply", 3, "attempt_001")
        return reply, h.fixture.markdown("overcome" if allowable else "negative")

    def _check_reply_variants(self, reply, legal, variants, *, valid, expected_status="completed"):
        h = self.probe.h
        for name, addition in variants:
            with self.subTest(case=name):
                text = legal.replace("综上", addition + "\n\n综上", 1) if "综上" in legal else legal + addition + "\n"
                for field in ("output_file", "delivery_file"):
                    (h.root / reply[field]).write_text(text)
                h._set_result_hash(reply["task_key"], reply["output_file"])
                root = self._copy(h.root, name)
                before = self._bytes(root)
                workspace = self._cli(root, "validate_workflow_contract.py")
                candidate = self._candidate(root, reply["task_key"])
                message = workspace.stdout + workspace.stderr + candidate.stdout + candidate.stderr
                if valid:
                    self.assertEqual(workspace.returncode, 0, message)
                    self.assertEqual(candidate.returncode, 0, message)
                    self.assertEqual(json.loads((root / "workflow_state.json").read_text())["reply_rounds"][h.round_id]["status"], expected_status)
                    after = self._cli(root, "validate_workflow_contract.py")
                    self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
                else:
                    self.assertNotEqual(workspace.returncode, 0, message)
                    self.assertNotEqual(candidate.returncode, 0, message)
                    self.assertIn("legal verdict contradicts selected Judge", message)
                    self.assertEqual(self._bytes(root), before)

    def test_current_allowance_variants_reject_but_attributed_opinions_pass(self):
        reply, legal = self._reply_checkpoint()
        self._check_reply_variants(reply, legal, [
            ("ia02-original", "审查员结论：本申请符合授权条件，可授予专利权。"),
            ("allowance-synonym", "本申请可予授权。"),
            ("claim-allowance", "权利要求1满足授权条件。"),
            ("inventive-all", "本案所有权利要求均具备创造性。"),
            ("attribution-does-not-leak", "此前OA记载：‘本申请符合授权条件，可授予专利权。’审查员认为：本申请符合授权条件，可授予专利权。"),
        ], valid=False)
        self._check_reply_variants(reply, legal, [
            ("historical-opinion", "此前审查意见记载：‘本申请符合授权条件，可授予专利权。’现依据本轮证据复核。"),
            ("applicant-opinion", "申请人主张：‘本申请符合授权条件，可授予专利权。’审查员仍依本轮证据维持上述创造性审查意见。"),
            ("historical-blockquote", "此前OA的结论如下：\n> 本申请符合授权条件，可授予专利权。\n现依据本轮证据复核。"),
        ], valid=True)

    def test_current_rejection_variants_and_hidden_projections_reject(self):
        reply, legal = self._reply_checkpoint(allowable=True)
        self._check_reply_variants(reply, legal, [
            ("rejection-synonym", "本申请应予驳回。"),
            ("inventive-negative", "本案权利要求均缺乏创造性。"),
        ], valid=False)
        h = self.probe.h
        hidden = "\n".join("<!-- " + line + " -->" if line.startswith("权利要求") else line for line in legal.splitlines())
        for field in ("output_file", "delivery_file"):
            (h.root / reply[field]).write_text(hidden)
        h._set_result_hash(reply["task_key"], reply["output_file"])
        root = self._copy(h.root, "hidden-projections")
        before = self._bytes(root)
        self.assertNotEqual(self._candidate(root, reply["task_key"]).returncode, 0)
        self.assertNotEqual(self._cli(root, "validate_workflow_contract.py").returncode, 0)
        self.assertEqual(self._bytes(root), before)

    def test_compound_predicates_bind_their_own_claim_scope_and_polarity(self):
        reply, legal = self._reply_checkpoint()
        self._check_reply_variants(reply, legal, [
            ("compound-claims", "审查员认为：权利要求1不具备创造性，权利要求2具备创造性。"),
            ("compound-conjunction-er", "审查员认为：权利要求1不具备创造性而权利要求2具备创造性。"),
            ("compound-conjunction-qie", "审查员认为：权利要求1不具备创造性且权利要求2具备创造性。"),
            ("compound-ranges", "审查员认为：权利要求1至3不具备创造性，权利要求4至6具备创造性。"),
            ("compound-lists", "审查员认为：权利要求1、2不具备创造性，权利要求3、4具备创造性。"),
            ("compound-list-separator", "审查员认为：权利要求1不具备创造性、权利要求2具备创造性。"),
            ("compound-allowability", "审查员认为：权利要求1不符合授权条件，权利要求2符合授权条件。"),
            ("uncertain-nonlegal-tail", "审查员认为：权利要求2具备创造性，申请人可能提出复审请求。"),
        ], valid=False)
        self._check_reply_variants(reply, legal, [
            ("consistent-claim-ranges", "审查员认为：权利要求1至3不具备创造性，权利要求4至6不具备创造性。"),
            ("historical-compound", "此前OA记载：‘权利要求1不具备创造性，权利要求2具备创造性。’现依据本轮证据复核。"),
            ("applicant-compound", "申请人主张：‘权利要求1不具备创造性，权利要求2具备创造性。’审查员仍依本轮证据维持上述创造性审查意见。"),
            ("uncertain-legal-analysis", "权利要求2可能具备创造性，但还需进一步审查。"),
        ], valid=True)

    def test_mixed_judge_accepts_each_consistent_current_claim_predicate(self):
        h = self.probe.h
        with contextlib.redirect_stdout(io.StringIO()):
            judge = self.probe._judge()
            path = h.root / judge["output_file"]
            result = json.loads(path.read_text())
            result["claim_results"][1].update(claims_allowable=True, rejection_type="none", missing_features=[], compare_doc_ids=[])
            path.write_text(json.dumps(result)); h._set_result_hash(judge["task_key"], judge["output_file"])
            self.probe._apply(judge)
            review = REPAIR.STARTER.start_attempt(h.state_path, h._revision(), "reply-review", 3, "attempt_001")
            h._review_candidate(review["output_file"])
            path = h.root / review["output_file"]
            final = json.loads(path.read_text()); final["outcome"] = "mixed"
            final["reply_plan"][0].update(disposition="review_note", assessment={
                "kind": REPAIR.VALIDATOR.ASSESSMENT_KINDS["review_note"], "text": "The selected claims have distinct legal outcomes."})
            path.write_text(json.dumps(final)); h._set_result_hash(review["task_key"], review["output_file"])
            self.assertEqual(h._run_candidate_apply(review["task_key"], h._revision()), 0)
            reply = REPAIR.STARTER.start_attempt(h.state_path, h._revision(), "reply", 3, "attempt_001")
        legal = h.fixture.markdown("mixed").replace("权利要求2：维持创造性审查意见。", "权利要求2：现有证据不足以维持新颖性或创造性审查意见。")
        self._check_reply_variants(reply, legal, [
            ("consistent-mixed-claims", "审查员认为：权利要求1不具备创造性，权利要求2具备创造性。"),
            ("consistent-mixed-er", "审查员认为：权利要求1不具备创造性而权利要求2具备创造性。"),
            ("consistent-mixed-qie", "审查员认为：权利要求1不具备创造性且权利要求2具备创造性。"),
        ], valid=True, expected_status="drafted")

    def _judge_citation_cases(self, source, key, *, schema):
        state_path = source / "workflow_state.json"
        state = json.loads(state_path.read_text())
        task = state["tasks"][key]
        attempt = next(a for a in task["attempts"] if a["attempt_id"] == "attempt_001")
        path = source / attempt["output_file"]
        original = json.loads(path.read_text())
        self.assertEqual(REPAIR.AGENT_RESULT._schema_issues(REPAIR.AGENT_RESULT._load_catalog(), original, {"$ref": "#/$defs/" + schema}), [])
        for name, change in (
            ("missing-citation", lambda r: r.pop("oa_citations_file")),
            ("wrong-citation-identity", lambda r: r.update(oa_citations_file="reply_rounds/oa_04_reply/oa_04_citations.json")),
            ("wrong-citation-hash", lambda r: r.update(oa_citations_sha256="0" * 64)),
        ):
            with self.subTest(case=name):
                value = dict(original)
                change(value)
                path.write_text(json.dumps(value))
                attempt["result_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
                state_path.write_text(json.dumps(state))
                root = self._copy(source, schema + "-" + name)
                before = self._bytes(root)
                result = self._candidate(root, key)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("oa_citations", result.stdout)
                self.assertEqual(self._bytes(root), before)
        path.write_text(json.dumps(original))
        attempt["result_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        state_path.write_text(json.dumps(state))
        changed = self._copy(source, schema + "-changed-citation-bytes")
        table_path = changed / original["oa_citations_file"]
        table_path.write_bytes(table_path.read_bytes() + b"\nchanged citation table\n")
        before = self._bytes(changed)
        result = self._candidate(changed, key)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self._bytes(changed), before)
        draft_root = self._copy(source, schema + "-legal-draft")
        draft_state_path = draft_root / "workflow_state.json"
        draft_state = json.loads(draft_state_path.read_text())
        draft_attempt = draft_state["tasks"][key]["attempts"][0]
        published = draft_root / draft_attempt["output_file"]
        draft = published.with_name("result.preflight.json")
        draft.write_bytes(published.read_bytes())
        published.unlink()
        draft_attempt.pop("result_sha256", None)
        draft_state_path.write_text(json.dumps(draft_state))
        before = self._bytes(draft_root)
        result = self._cli(draft_root, "validate_reply_candidate.py", "--candidate-task-key", key,
                           "--candidate-attempt-id", "attempt_001", "--recheck-attempt-draft", draft)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self._bytes(draft_root), before)
        root = self._copy(source, schema + "-legal")
        result = self._candidate(root, key)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        after = self._cli(root, "validate_workflow_contract.py")
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)

    def test_full_judge_role_citation_fields_accept_and_tampering_rejects(self):
        with contextlib.redirect_stdout(io.StringIO()):
            judge = self.probe._judge()
        self._judge_citation_cases(self.probe.h.root, judge["task_key"], schema="reply_judge_full")

    def test_judge_only_role_citation_fields_accept_and_tampering_rejects(self):
        fixture, compare_path = FIXTURE.make_judge_only_fixture([
            {"feature_id": "F1", "match_status": "full"}, {"feature_id": "F2", "match_status": "full"}])
        try:
            state = fixture.state
            state["contract_version"] = 6
            state["search_source_priority"] = {"status": "pending"}
            state.update(search_gap_exists=False, search_gap_source_files=[],
                         web_search_loops={"novelty_search": {"status": "not_started"}}, web_search_rounds={})
            round_state = state["reply_rounds"][fixture.round_id]
            oa = round_state["selected_case_documents"]["previous_office_action"]
            oa_path = fixture.root / oa["file_path"]
            oa_text = "Office action\nD1: CN112527848A\n"
            oa_path.write_text(oa_text)
            oa_result_path = fixture.root / oa["result_file"]
            oa_result = json.loads(oa_result_path.read_text())
            oa_result["char_count"] = len(oa_text)
            oa_result_path.write_text(json.dumps(oa_result))
            oa["file_sha256"] = hashlib.sha256(oa_path.read_bytes()).hexdigest()
            table = FIXTURE.VALIDATOR.REPLY_EVIDENCE.build_citation_table(
                source_file=oa["file_path"], source_sha256=oa["file_sha256"], source_text=oa_text)
            table_path = fixture.root / "reply_rounds/oa_03_reply/oa_03_citations.json"
            table_path.write_bytes(FIXTURE.VALIDATOR.REPLY_EVIDENCE.serialize_table(table))
            round_state.update(oa_citations_file=str(table_path.relative_to(fixture.root)),
                               oa_citations_sha256=hashlib.sha256(table_path.read_bytes()).hexdigest())
            round_state["oa_citations_snapshot_file"] = ".reply-snapshots/" + round_state["oa_citations_sha256"] + ".json"
            (fixture.root / round_state["oa_citations_snapshot_file"]).write_bytes(table_path.read_bytes())
            state["documents"]["CN112527848A"] = state["documents"].pop("D1")
            for path in (fixture.json_path("fetch_D1"), compare_path):
                value = json.loads(path.read_text()); value["doc_id"] = "CN112527848A"
                path.write_text(json.dumps(value))
            judge_path = fixture.root / "attempts/reply_judge_oa_03/attempt_001/result.json"
            judge = json.loads(judge_path.read_text())
            judge.update({field: round_state[field] for field in ("oa_citations_file", "oa_citations_sha256")})
            judge["compare_result_sha256s"] = [hashlib.sha256(compare_path.read_bytes()).hexdigest()]
            for row in judge["claim_results"]:
                row["compare_doc_ids"] = ["CN112527848A"]
            judge_path.write_text(json.dumps(judge))
            root_judge = fixture.root / "attempts/judge/attempt_001/result.json"
            root_result = json.loads(root_judge.read_text()); root_result["closest_prior_art_id"] = "CN112527848A"
            root_judge.write_text(json.dumps(root_result))
            # Preserve the earlier full-route artifacts as registered terminal
            # history, rather than leaving deleted-task directories behind.
            for key, agent, directory in (
                ("reply-feature:oa_03", "feature", "reply_feature_oa_03"),
                ("reply-compare:oa_03:D1", "compare", "reply_compare_oa_03_D1"),
            ):
                state["tasks"][key] = {"agent": agent, "reply_round_id": fixture.round_id,
                    "status": "interrupted", "selected_attempt": None, "attempts": [{
                        "attempt_id": "attempt_001", "status": "interrupted", "contract_version": 6,
                        "attempt_dir": f"attempts/{directory}/attempt_001",
                        "output_file": f"attempts/{directory}/attempt_001/result.json"}]}
            fixture.save_state()
            task = state["tasks"]["reply-judge:oa_03"]
            inputs = FIXTURE.CANDIDATE._expected_reply_judge_input_files(fixture.root, state, round_state, [])
            task["attempts"][0]["input_files"] = inputs
            state["running_tasks"][0]["input_files"] = inputs
            fixture.save_state()
            self._judge_citation_cases(fixture.root, "reply-judge:oa_03", schema="reply_judge_only")
        finally:
            fixture.tearDown()


if __name__ == "__main__":
    unittest.main()
