"""Report failure sources use their own attempt version and dispatch permissions."""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import unittest

from tests import test_coordinator_v7_acceptance as acceptance
from tests import test_prepare_report_result as report_result
from tests import test_case_completion as completed_case
from scripts import report_semantics


class ReportFailureDisclosureInputTests(unittest.TestCase):
    def case_with_judge(self):
        f = acceptance.CoordinatorV7AcceptanceTest("runTest")
        f.setUp()
        self.addCleanup(f.tearDown)
        selected = f.install_legacy_selected_review_basis()["CN115034454A"]
        candidate = f.register_and_resolve_legacy_fetch_candidate("CN115034454A", selected)
        dispatch = f.start_compare_from_selected_fetch("CN115034454A", candidate, selected["task_key"])["dispatch"]
        f.publish_legacy_fetch_compare("CN115034454A", candidate, selected, dispatch)
        f.publish_selected_judge()
        return f

    def add_paper_and_screen(self, f, *, h_version=6, h_hash=None):
        state = f.read_state()
        pointers = {}
        for key, agent, version, payload in (
            ("pscreen:failure", "pscreen", h_version, {"need_fulltext": [{"external_doc_id": "failed-paper", "matched_features": ["F1"]}]}),
            ("fetch:failure", "fetch", 6, {"mode": "paper_doi", "status": "partial", "external_doc_id": "failed-paper", "doc_id": "NPL:failed-paper", "title": "Exact receipt paper", "doi": "10.1234/failure", "error": "Incomplete source text", "error_code": "FULLTEXT_INCOMPLETE", "h_result_file": "attempts/pscreen_failure/attempt_001/result.json"}),
        ):
            path = f"attempts/{key.replace(':', '_')}/attempt_001/result.json"
            full = f.case / path
            full.parent.mkdir(parents=True)
            full.write_text(json.dumps({"task_key": key, "attempt_id": "attempt_001", **payload}))
            attempt = {"attempt_id": "attempt_001", "status": "completed" if agent == "pscreen" else "failed", "contract_version": version, "output_file": path, "attempt_dir": str(full.parent.relative_to(f.case))}
            if version == 7:
                attempt["executor"] = {"mode": "coordinator", "execution_id": "registered-v7-failure-screen"}
            if agent == "pscreen" and h_hash is not None:
                attempt["result_sha256"] = h_hash
            state["tasks"][key] = {"agent": agent, "status": attempt["status"], "selected_attempt": None, "attempts": [attempt]}
            pointers[agent] = path
        state["documents"]["failed-paper"] = {"doc_type": "paper", "task_key": "fetch:failure", "f_status": "partial"}
        f.write_state(state)
        return pointers, copy.deepcopy(state["tasks"])

    def report_cli(self, f, dispatch, mode):
        return subprocess.run(["python3", str(f.checkout / "scripts/prepare_report_result.py"), "--task", str(f.case), "--task-key", "report", "--attempt-id", dispatch["attempt_id"], mode], capture_output=True, text=True)

    def write_dispatch_report(self, f, dispatch):
        # No Report manifest or workflow_state reads: the specialist uses only
        # the exact failure payload and follow-up instructions it received.
        lines = ["# Report", "", "## 新颖性", "当前材料未证明完整公开。", "", "## 创造性", "当前材料不足以支持驳回。", "", "## 检索", "", "### 论文全文获取失败清单", "", "|论文|状态|失败原因|F原记录|H原记录|", "|---|---|---|---|---|"]
        for p in dispatch["role_io"]["failure_disclosure"]["papers"]:
            lines.append(f"|{p['title']}|{p['status']}|{p['failure_reason']}|{p['f_result_file']}|{p['h_result_file']}|")
        follow = dispatch["follow_up_search"]
        if follow["required"]:
            suggestion = {"target_features": dispatch["target_features"], "search_purpose": "supplementary patent search", "query_zh": "TACD:((区域 OR 地区) S 碳排放)", "query_en": "TACD:((regional OR area) 2W carbon)"}
            follow = {"required": True, "reason": follow["reason"], "suggestions": [suggestion]}
            relative = dispatch["attempt_dir"] + "/follow-up.json"
            (f.case / relative).write_text(json.dumps(follow))
            completed = subprocess.run(["python3", str(f.checkout / "scripts/prepare_report_manifest.py"), "--workspace-root", str(f.case), "--attempt-id", dispatch["attempt_id"], "--current-evidence", "--follow-up-file", relative], capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            lines.extend(["", "### 后续检索建议", "", "#### " + suggestion["search_purpose"], "目标特征：" + "、".join(suggestion["target_features"]), "中文检索式：", "```text", suggestion["query_zh"], "```", "英文检索式：", "```text", suggestion["query_en"], "```"])
        lines.extend(["", report_semantics.evidence_markdown(dispatch["role_io"]["report_semantics"]), "", report_semantics.conclusion_markdown(dispatch["role_io"]["report_semantics"]), "", "<!-- REPORT_END -->", ""])
        (f.case / dispatch["draft_file"]).write_text("\n".join(lines))

    def test_legacy_unhashed_fetch_and_h_sources_pass_full_report_cli_without_rewriting_history(self):
        f = self.case_with_judge()
        pointers, old_tasks = self.add_paper_and_screen(f)
        old_bytes = {p: (f.case / p).read_bytes() for p in pointers.values()}
        dispatch = f.run_action("start", {"agent": "report", "executor": {"mode": "coordinator", "execution_id": "failure-input-report"}})["dispatch"]
        self.assertEqual(dispatch["failure_disclosure"], dispatch["role_io"]["failure_disclosure"])
        inputs = dispatch["role_io"]["failure_disclosure"]["inputs"]
        self.assertEqual({p["path"] for p in inputs}, set(pointers.values()))
        for binding in inputs:
            self.assertEqual(binding["integrity"], "dispatch_observed_sha256")
            self.assertIsNone(binding["registered_sha256"])
        self.assertFalse(set(pointers.values()) & {p["path"] for p in dispatch["selected_evidence_results"]})
        self.write_dispatch_report(f, dispatch)
        for mode in ("check", "publish"):
            result = self.report_cli(f, dispatch, mode)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        accepted = f.run_action("accept", {"task_key": "report", "attempt_id": dispatch["attempt_id"]})
        self.assertEqual(accepted["status"], "accepted")
        state = f.read_state()
        for key in ("pscreen:failure", "fetch:failure"):
            self.assertEqual(state["tasks"][key], old_tasks[key])
        for pointer, data in old_bytes.items():
            self.assertEqual((f.case / pointer).read_bytes(), data)
        manifest = json.loads((f.case / dispatch["attempt_dir"] / "report.json").read_text())
        self.assertFalse(set(pointers.values()) & {p["path"] for p in manifest["selected_evidence_manifest"]})

    def test_v7_h_requires_hash_and_declared_legacy_h_hash_is_not_bypassed(self):
        for version, declared in ((7, None), (6, "0" * 64)):
            with self.subTest(version=version):
                f = self.case_with_judge()
                self.add_paper_and_screen(f, h_version=version, h_hash=declared)
                before = f.state_path.read_bytes()
                rejected = f.run_action("start", {"agent": "report", "executor": {"mode": "coordinator", "execution_id": "invalid-h-report"}}, success=False)
                self.assertIn("SHA-256", rejected["error"])
                self.assertEqual(f.state_path.read_bytes(), before)

    def test_old_running_report_requires_new_attempt_but_old_completed_manifest_stays_readable(self):
        fixture = report_result.PrepareReportResultTest("runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        state_path = fixture.root / "workflow_state.json"
        state = json.loads(state_path.read_text())
        state["tasks"]["report"]["attempts"][0]["role_io"].pop("failure_disclosure")
        state_path.write_text(json.dumps(state))
        before = state_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "start a new Report attempt"):
            report_result.RESULT.init(fixture.root, "report", "attempt_001")
        self.assertEqual(state_path.read_bytes(), before)
        # Existing completed fixture has neither new manifest field nor new IO.
        old = completed_case.CaseCompletionTest("runTest")
        old.setUp()
        self.addCleanup(old.tearDown)
        root = old.make_case()
        manifest = root / "attempts/report/attempt_001/report.json"
        self.assertNotIn("failure_disclosure", json.loads(manifest.read_text()))
        errors = []
        report_result.RESULT.DRAFT_CHECK.VALIDATOR.validate_report_markdown(root / "attempts/report/attempt_001/report.md", errors, state=json.loads((root / "workflow_state.json").read_text()), task_dir=root, strict=True)
        self.assertEqual(errors, [])
