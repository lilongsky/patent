import hashlib
import importlib.util
import json
import subprocess
import unittest
from pathlib import Path

from tests import test_case_completion as case_fixture


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("prepare_report_result_test", ROOT / "scripts/prepare_report_result.py")
RESULT = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(RESULT)


class PrepareReportResultTest(unittest.TestCase):
    def setUp(self):
        self.fixture = case_fixture.CaseCompletionTest("runTest")
        self.fixture.setUp()
        self.root = self.fixture.make_case()
        self._make_running_v7_report()
        (self.root / "attempts/report/attempt_001/report.preflight.json").unlink()
        RESULT.init(self.root, "report", "attempt_001")

    def tearDown(self):
        self.fixture.tearDown()

    def _freeze_report_io(self, state, attempt):
        attempt["role_io"] = RESULT.MANIFEST.V7.derive_role_io(self.root, state, "report", {})
        attempt["role_io"]["report_context"] = RESULT.MANIFEST.V7.report_context(state)
        attempt["selected_inputs"] = attempt["role_io"]["selected_inputs"]
        attempt["input_files"] = attempt["role_io"]["input_files"]
        for marker in state.get("running_tasks", []):
            if marker.get("task_key") == "report" and marker.get("attempt_id") == attempt["attempt_id"]:
                marker["input_files"] = attempt["input_files"]

    def _render_frozen_semantics(self, draft, attempt_id="attempt_001"):
        from scripts import report_semantics
        state = json.loads((self.root / "workflow_state.json").read_text())
        projection = next(item for item in state["tasks"]["report"]["attempts"] if item["attempt_id"] == attempt_id)["role_io"]["report_semantics"]
        text = draft.read_text()
        prefix = text.split("## 最终结论")[0]
        if "## 逐项权利要求与全文证据" in prefix:
            prefix = prefix.split("## 逐项权利要求与全文证据")[0]
        draft.write_text(prefix.rstrip() + "\n\n" + report_semantics.evidence_markdown(projection) + "\n\n" + report_semantics.conclusion_markdown(projection) + "\n\n<!-- REPORT_END -->\n")

    def _make_running_v7_report(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        attempt = state["tasks"]["report"]["attempts"][0]
        attempt.update({
            "status": "running",
            "contract_version": 7,
            "executor": {"mode": "specialist", "execution_id": "exec_report_001", "runtime_task_id": "runtime-report-1"},
        })
        attempt.pop("result_sha256", None)
        task = state["tasks"]["report"]
        task.update({"status": "running", "selected_attempt": None})
        state.update({"schema_version": 3, "contract_version": 7})
        state["coordination"] = RESULT.MANIFEST.V7.initial_coordination()
        self._freeze_report_io(state, attempt)
        state["running_tasks"] = [{
            "task_key": "report",
            "agent": "report",
            "attempt_id": "attempt_001",
            "status": "running",
            "contract_version": 7,
            "executor": attempt["executor"],
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": attempt["input_files"],
        }]
        report_dir = self.root / attempt["attempt_dir"]
        report = report_dir / "report.md"
        manifest = report_dir / "report.json"
        report_data, manifest_data = report.read_bytes(), manifest.read_bytes()
        report.unlink()
        manifest.unlink()
        (report_dir / "report.preflight.md").write_bytes(report_data)
        (report_dir / "report.preflight.json").write_bytes(manifest_data)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self._render_frozen_semantics(report_dir / "report.preflight.md")

    def test_init_returns_bound_paths_and_preserves_existing_manifest(self):
        before = (self.root / "report.md").read_bytes()
        receipt = RESULT.init(self.root, "report", "attempt_001")
        self.assertEqual(receipt["draft_file"], "attempts/report/attempt_001/report.preflight.md")
        self.assertEqual(receipt["manifest_file"], "attempts/report/attempt_001/report.preflight.json")
        self.assertEqual(receipt["output_file"], "attempts/report/attempt_001/report.md")
        self.assertEqual((self.root / "report.md").read_bytes(), before)
        self.assertFalse((self.root / receipt["output_file"]).exists())

    def test_fresh_init_creates_manifest_without_any_previous_report_json(self):
        staging = self.root / "attempts/report/attempt_001/report.preflight.json"
        staging.unlink()
        (self.root / "report.json").unlink()
        receipt = RESULT.init(self.root, "report", "attempt_001")
        self.assertTrue(staging.is_file())
        self.assertTrue(receipt["manifest_ready"])
        manifest = json.loads(staging.read_text())
        state = json.loads((self.root / "workflow_state.json").read_text())
        self.assertEqual(manifest["report_context"], state["tasks"]["report"]["attempts"][0]["role_io"]["report_context"])
        self.assertEqual(manifest["contract_version"], 7)
        self.assertFalse((self.root / "report.json").exists())
        self.assertTrue(RESULT.check(self.root, "report", "attempt_001")["valid"])

    def test_init_rejects_missing_or_tampered_frozen_io_and_context(self):
        state_path = self.root / "workflow_state.json"
        original = json.loads(state_path.read_text())
        before = (self.root / "attempts/report/attempt_001/report.preflight.json").read_bytes()
        for field in ("role_io", "selected_inputs", "report_context"):
            state = json.loads(json.dumps(original))
            attempt = state["tasks"]["report"]["attempts"][0]
            if field == "role_io":
                attempt.pop(field)
            else:
                attempt["role_io"].pop(field)
            state_path.write_text(json.dumps(state))
            with self.assertRaises(ValueError):
                RESULT.init(self.root, "report", "attempt_001")
            self.assertEqual((self.root / "attempts/report/attempt_001/report.preflight.json").read_bytes(), before)
        state_path.write_text(json.dumps(original))
        changed = json.loads(json.dumps(original))
        changed["coordination"]["evidence_revision"] += 1
        state_path.write_text(json.dumps(changed))
        with self.assertRaisesRegex(ValueError, "context changed"):
            RESULT.init(self.root, "report", "attempt_001")
        self.assertEqual((self.root / "attempts/report/attempt_001/report.preflight.json").read_bytes(), before)

    def test_new_report_binds_new_judge_preserving_completed_historical_bytes(self):
        first = RESULT.publish(self.root, "report", "attempt_001")
        history = {leaf: (self.root / "attempts/report/attempt_001" / leaf).read_bytes() for leaf in ("report.md", "report.json")}
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text())
        old_judge = state["tasks"]["judge"]["attempts"][0]
        judge = json.loads((self.root / old_judge["output_file"]).read_text())
        judge["attempt_id"] = "attempt_002"
        judge["novelty_conclusion"] = "updated authoritative Judge conclusion"
        judge_dir = self.root / "attempts/judge/attempt_002"
        judge_dir.mkdir()
        judge_path = judge_dir / "result.json"
        judge_path.write_text(json.dumps(judge, ensure_ascii=False))
        new_judge = {**old_judge, "attempt_id": "attempt_002", "attempt_dir": "attempts/judge/attempt_002", "output_file": "attempts/judge/attempt_002/result.json", "result_sha256": hashlib.sha256(judge_path.read_bytes()).hexdigest()}
        state["tasks"]["judge"]["attempts"].append(new_judge)
        state["tasks"]["judge"]["selected_attempt"] = "attempt_002"
        old_report = state["tasks"]["report"]["attempts"][0]
        old_report["status"] = "completed"
        new_report = {**old_report, "attempt_id": "attempt_002", "status": "running", "attempt_dir": "attempts/report/attempt_002", "output_file": "attempts/report/attempt_002/report.md"}
        self._freeze_report_io(state, new_report)
        state["tasks"]["report"]["attempts"].append(new_report)
        state["running_tasks"][0].update({key: new_report[key] for key in ("attempt_id", "attempt_dir", "output_file", "input_files")})
        (self.root / new_report["attempt_dir"]).mkdir()
        state_path.write_text(json.dumps(state))
        receipt = RESULT.init(self.root, "report", "attempt_002")
        manifest = json.loads((self.root / receipt["manifest_file"]).read_text())
        self.assertEqual(manifest["selected_judge"]["path"], new_judge["output_file"])
        self.assertEqual(manifest["judge_summary"]["novelty_conclusion"], judge["novelty_conclusion"])
        (self.root / receipt["draft_file"]).write_bytes(history["report.md"])
        self._render_frozen_semantics(self.root / receipt["draft_file"], "attempt_002")
        self.assertTrue(RESULT.check(self.root, "report", "attempt_002")["valid"])
        RESULT.publish(self.root, "report", "attempt_002")
        for leaf, data in history.items():
            self.assertEqual((self.root / "attempts/report/attempt_001" / leaf).read_bytes(), data)

    def test_pending_follow_up_can_be_completed_via_supported_cli(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text())
        judge_path = self.root / "attempts/judge/attempt_001/result.json"
        judge = json.loads(judge_path.read_text())
        judge.update({"claims_allowable": None, "rejection_type": None, "legal_conclusion_ready": False, "conclusion_status": "provisional", "claim_results": []})
        judge_path.write_text(json.dumps(judge, ensure_ascii=False))
        state["tasks"]["judge"]["attempts"][0]["result_sha256"] = hashlib.sha256(judge_path.read_bytes()).hexdigest()
        self._freeze_report_io(state, state["tasks"]["report"]["attempts"][0])
        state_path.write_text(json.dumps(state))
        staging = self.root / "attempts/report/attempt_001/report.preflight.json"
        staging.unlink()
        receipt = RESULT.init(self.root, "report", "attempt_001")
        self.assertFalse(receipt["manifest_ready"])
        self.assertEqual(receipt["pending_requirements"], ["coordinator_follow_up_search_expressions"])
        pending_bytes = staging.read_bytes()
        self.assertFalse(RESULT.check(self.root, "report", "attempt_001")["valid"])
        self.assertEqual(staging.read_bytes(), pending_bytes)
        with self.assertRaisesRegex(RESULT.ReportResultError, "report draft rejected"):
            RESULT.publish(self.root, "report", "attempt_001")
        payload = {
            "required": True, "reason": receipt["follow_up_search"]["reason"],
            "suggestions": [{"target_features": receipt["target_features"], "search_purpose": "围绕普通技术特征缺口检索", "query_zh": "TACD:((第一步骤 OR 初始操作) S 方法)", "query_en": "TACD:((first OR initial) 2W step+)"}],
        }
        payload_file = self.root / "attempts/report/attempt_001/follow-up.json"
        payload_file.write_text(json.dumps(payload, ensure_ascii=False))
        completed = subprocess.run([
            "python3", str(ROOT / "scripts/prepare_report_manifest.py"),
            "--workspace-root", str(self.root), "--attempt-id", "attempt_001", "--current-evidence",
            "--follow-up-file", "attempts/report/attempt_001/follow-up.json",
        ], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertTrue(json.loads(completed.stdout)["manifest_ready"])
        complete_bytes = staging.read_bytes()
        self.assertEqual(json.loads(complete_bytes)["judge_summary"]["claims_allowable"], None)
        self.assertEqual(json.loads(complete_bytes)["judge_summary"]["rejection_type"], None)
        suggestion = json.loads(complete_bytes)["follow_up_search"]["suggestions"][0]
        draft = self.root / receipt["draft_file"]
        draft.write_text("\n".join([
            "# 报告", "## 新颖性", "当前仅有阶段事实。", "## 创造性", "结论尚不确定。", "## 检索",
            "### 后续检索建议", "#### " + suggestion["search_purpose"],
            "目标特征：" + "、".join(suggestion["target_features"]), "中文检索式：", "```text", suggestion["query_zh"], "```",
            "英文检索式：", "```text", suggestion["query_en"], "```", "## 最终结论", "当前证据不足。", "<!-- REPORT_END -->", "",
        ]), encoding="utf-8")
        self._render_frozen_semantics(draft)
        check = RESULT.check(self.root, "report", "attempt_001")
        self.assertTrue(check["valid"], check["errors"])
        self.assertEqual(staging.read_bytes(), complete_bytes)
        self.assertTrue(RESULT.init(self.root, "report", "attempt_001")["manifest_ready"])
        RESULT.publish(self.root, "report", "attempt_001")
        self.assertEqual((self.root / "attempts/report/attempt_001/report.json").read_bytes(), complete_bytes)

    def test_fresh_manifest_discloses_registered_failed_and_no_output_papers(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text())
        relative = "attempts/fetch_paper_failed/attempt_001/result.json"
        output = self.root / relative
        output.parent.mkdir(parents=True)
        output.write_text(json.dumps({"mode": "paper_doi", "status": "partial", "doc_id": "NPL_1", "external_doc_id": "paper-1", "title": "Known paper", "doi": "10.1234/example", "error_code": "INCOMPLETE_TEXT", "error": "Full text incomplete", "identity_check": {"status": "verified"}}))
        state["tasks"]["fetch_paper_failed"] = {"agent": "fetch", "status": "failed", "selected_attempt": None, "attempts": [{"attempt_id": "attempt_001", "status": "failed", "output_file": relative, "result_sha256": hashlib.sha256(output.read_bytes()).hexdigest()}]}
        missing_relative = "attempts/fetch_paper_missing/attempt_001/result.json"
        state["tasks"]["fetch_paper_missing"] = {"agent": "fetch", "status": "failed", "selected_attempt": None, "attempts": [{"attempt_id": "attempt_001", "status": "failed", "output_file": missing_relative}]}
        state.setdefault("documents", {})["paper-1"] = {"doc_type": "paper", "task_key": "fetch_paper_failed", "f_status": "partial", "selected_result_file": relative}
        state["documents"]["paper-2"] = {"doc_type": "paper", "task_key": "fetch_paper_missing", "f_status": "abandoned", "reason": "user_declined_manual_fulltext", "doi": "10.1234/missing"}
        self._freeze_report_io(state, state["tasks"]["report"]["attempts"][0])
        state_path.write_text(json.dumps(state))
        staging = self.root / "attempts/report/attempt_001/report.preflight.json"
        staging.unlink()
        RESULT.init(self.root, "report", "attempt_001")
        papers = json.loads(staging.read_text())["failed_paper_fulltexts"]
        self.assertEqual(len(papers), 2)
        self.assertEqual(papers[0]["f_result_file"], relative)
        self.assertEqual(papers[0]["failure_reason"], "Full text incomplete")
        self.assertEqual(papers[0]["identity_check_status"], "verified")
        self.assertEqual(papers[1]["status"], "abandoned")
        self.assertIsNone(papers[1]["f_result_file"])
        self.assertIsNone(papers[1]["identity_check_status"])
        self.assertEqual(papers[1]["registered_f_output_file"], missing_relative)
        self.assertEqual(papers[1]["result_availability"], "missing")
        self.assertEqual(papers[1]["manual_fulltext_status"], "user_declined")
        # The actual supplied-material v7 flow uses candidate_document,
        # while legacy DOI Fetch remains readable through the same contract.
        candidate_result = json.loads(output.read_text())
        candidate_result.update(mode="candidate_document", doc_type="paper", identity_kind="doi", doc_id="10.1234/example")
        candidate_result.pop("doi")
        output.write_text(json.dumps(candidate_result))
        state["tasks"]["fetch_paper_failed"]["attempts"][0]["result_sha256"] = hashlib.sha256(output.read_bytes()).hexdigest()
        self._freeze_report_io(state, state["tasks"]["report"]["attempts"][0])
        state_path.write_text(json.dumps(state))
        staging.unlink()
        receipt = RESULT.init(self.root, "report", "attempt_001")
        candidate_papers = json.loads(staging.read_text())["failed_paper_fulltexts"]
        expected_candidate_papers = json.loads(json.dumps(papers))
        expected_candidate_papers[0]["doc_id"] = "10.1234/example"
        self.assertEqual(candidate_papers, expected_candidate_papers)
        self.assertEqual(candidate_papers[0]["doi"], "10.1234/example")
        draft = self.root / receipt["draft_file"]
        draft.write_text("# 报告\n\n## 新颖性\n\n## 创造性\n\n## 检索\n\n### 论文全文获取失败清单\n\n|论文|状态|失败原因|\n|---|---|---|\n|Known paper|partial|Full text incomplete; attempts/fetch_paper_failed/attempt_001/result.json|\n|10.1234/missing|abandoned|user_declined_manual_fulltext|\n\n## 最终结论\n\n上述失败事实不构成可引证现有技术。\n\n<!-- REPORT_END -->\n", encoding="utf-8")
        self._render_frozen_semantics(draft)
        checked = RESULT.check(self.root, "report", "attempt_001")
        self.assertTrue(checked["valid"], checked["errors"])
        published = RESULT.publish(self.root, "report", "attempt_001")
        self.assertEqual(json.loads((self.root / published["manifest_file"]).read_text())["failed_paper_fulltexts"], expected_candidate_papers)
        before = staging.read_bytes()
        output.write_text("{}")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            RESULT.init(self.root, "report", "attempt_001")
        self.assertEqual(staging.read_bytes(), before)

    def test_check_does_not_bootstrap_a_missing_manifest(self):
        staging = self.root / "attempts/report/attempt_001/report.preflight.json"
        staging.unlink()
        with self.assertRaises(ValueError):
            RESULT.check(self.root, "report", "attempt_001")
        self.assertFalse(staging.exists())

    def test_check_is_strict_repeatable_and_non_mutating(self):
        before = {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in self.root.rglob("*") if path.is_file()
        }
        for _ in range(2):
            receipt = RESULT.check(self.root, "report", "attempt_001")
            self.assertTrue(receipt["valid"], receipt)
            self.assertTrue(receipt["strict"])
            self.assertTrue(receipt["state_checked"])
        after = {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in self.root.rglob("*") if path.is_file()
        }
        self.assertEqual(before, after)

    def test_invalid_draft_is_repairable_and_publish_fails_closed(self):
        draft = self.root / "attempts/report/attempt_001/report.preflight.md"
        draft.write_text("not a complete report\n", encoding="utf-8")
        receipt = RESULT.check(self.root, "report", "attempt_001")
        self.assertFalse(receipt["valid"])
        self.assertTrue(receipt["errors"])
        with self.assertRaisesRegex(RESULT.ReportResultError, "report draft rejected"):
            RESULT.publish(self.root, "report", "attempt_001")
        self.assertFalse((self.root / "attempts/report/attempt_001/report.md").exists())

    def test_publish_freezes_only_attempt_artifacts_and_is_idempotent(self):
        root_report = (self.root / "report.md").read_bytes()
        root_manifest = (self.root / "report.json").read_bytes()
        receipt = RESULT.publish(self.root, "report", "attempt_001")
        self.assertEqual(receipt["status"], "published")
        self.assertEqual(receipt["output_file"], "attempts/report/attempt_001/report.md")
        self.assertEqual(receipt["manifest_file"], "attempts/report/attempt_001/report.json")
        attempt_dir = self.root / "attempts/report/attempt_001"
        self.assertEqual((attempt_dir / "report.md").read_bytes(), (attempt_dir / "report.preflight.md").read_bytes())
        self.assertEqual(hashlib.sha256((attempt_dir / "report.json").read_bytes()).hexdigest(), hashlib.sha256((attempt_dir / "report.preflight.json").read_bytes()).hexdigest())
        self.assertEqual((self.root / "report.md").read_bytes(), root_report)
        self.assertEqual((self.root / "report.json").read_bytes(), root_manifest)
        self.assertEqual(RESULT.publish(self.root, "report", "attempt_001"), receipt)

    def test_publish_binds_declared_markdown_hash_only_at_freeze(self):
        manifest_path = self.root / "attempts/report/attempt_001/report.preflight.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["report_sha256"] = "0" * 64
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        receipt = RESULT.publish(self.root, "report", "attempt_001")
        final = json.loads((self.root / receipt["manifest_file"]).read_text(encoding="utf-8"))
        actual = hashlib.sha256((self.root / receipt["output_file"]).read_bytes()).hexdigest()
        self.assertEqual(final["report_sha256"], actual)

    def test_rejects_stale_or_legacy_attempt(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["report"]["attempts"][0]["contract_version"] = 6
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(RESULT.ReportResultError, "running v7 attempt"):
            RESULT.init(self.root, "report", "attempt_001")


if __name__ == "__main__":
    unittest.main()
