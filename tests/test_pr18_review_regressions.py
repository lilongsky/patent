"""Independent CLI acceptance of PR18's late scope and Report disclosure repairs."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import shutil
import subprocess
import unittest

from tests import test_coordinator_v7_acceptance as acceptance
from tests import test_coordinator_v7_material_lifecycle as lifecycle
from tests import test_validate_workflow_contract as legacy


class PR18ReviewRegressions(unittest.TestCase):
    def test_late_normalization_acceptance_cannot_restore_excluded_material_actions(self):
        helper = lifecycle.CoordinatorV7MaterialLifecycleTest("runTest")
        helper.setUp()
        self.addCleanup(helper.tearDown)
        material_a = helper._register_pdf(requested_actions=["fetch", "compare"])
        first = helper._accept_normalization(material_a, "CN115034454A first source", "pr18-scope-first")
        initial = helper.case.read_state()
        original_candidate = next(iter(initial["coordination"]["candidates"]))
        originals = {relative: (helper.case.case / relative).read_bytes() for relative in (
            first["normalized_path"], first["dispatch"]["output_file"],
            initial["coordination"]["materials"][material_a]["path"],
        )}
        material_b = helper.case.run_action("register-material", {
            "source": "CN999999999A", "source_kind": "publication_number", "source_type": "user",
            "purposes": ["document_review"], "requested_actions": ["fetch", "compare"],
            "required_by": "user_explicit_all",
        })["material_id"]
        helper.case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": first["dispatch"]["task_key"],
            "reason": "Retry normalization before the user's next scope instruction.",
        })
        original_run = helper.case.run_action

        def change_scope_after_start(action, payload=None, **kwargs):
            result = original_run(action, payload, **kwargs)
            if action == "start" and payload.get("executor", {}).get("execution_id") == "pr18-scope-second":
                original_run("record-intent", {
                    "instruction": "Only process material B now.", "scope": "specified_materials",
                    "material_ids": [material_b], "requested_actions": ["fetch", "compare"],
                })
                obligations = helper.case.read_state()["coordination"]["obligations"]
                for action_name in ("fetch", "compare"):
                    self.assertEqual(obligations[f"obl_{original_candidate}_{action_name}"]["status"], "withdrawn")
            return result

        helper.case.run_action = change_scope_after_start
        second = helper._accept_normalization(material_a, "CN115034454A second source", "pr18-scope-second")
        state = helper.case.read_state()
        coordination = state["coordination"]
        a_candidates = {key: value for key, value in coordination["candidates"].items() if value["material_id"] == material_a}
        self.assertEqual(len(a_candidates), 2)
        for key in a_candidates:
            for action_name in ("fetch", "compare"):
                self.assertNotEqual(coordination["obligations"].get(f"obl_{key}_{action_name}", {}).get("status"), "required")
        for action_name in ("fetch", "compare"):
            self.assertEqual(coordination["obligations"][f"obl_{original_candidate}_{action_name}"]["status"], "withdrawn")
        ready = helper.case.run_action("inspect")["ready"]
        self.assertFalse(any(item == f"start:fetch_candidate:{key}" for key in a_candidates for item in ready))
        for relative, data in originals.items():
            self.assertEqual((helper.case.case / relative).read_bytes(), data)
        self.assertEqual((helper.case.case / second["normalized_path"]).read_text(), "CN115034454A second source")

    def _case_with_judge(self):
        fixture = acceptance.CoordinatorV7AcceptanceTest("runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        selected = fixture.install_legacy_selected_review_basis()["CN115034454A"]
        candidate = fixture.register_and_resolve_legacy_fetch_candidate("CN115034454A", selected)
        dispatch = fixture.start_compare_from_selected_fetch("CN115034454A", candidate, selected["task_key"])["dispatch"]
        fixture.publish_legacy_fetch_compare("CN115034454A", candidate, selected, dispatch)
        fixture.publish_selected_judge()
        return fixture

    def _install_failed_paper(self, fixture, *, version=6, registered_hash=False):
        donor = legacy.TaskWorkspaceValidationTest("runTest")
        donor.setUp()
        self.addCleanup(donor.tearDown)
        source_root = donor.make_task(attempt_status="failed", selected=None)
        source_state = json.loads((source_root / "workflow_state.json").read_text())
        task = copy.deepcopy(source_state["tasks"]["fetch:paper_001"])
        attempt = task["attempts"][0]
        relative = attempt["output_file"]
        payload = json.loads((source_root / relative).read_text())
        payload.update(status="partial", title="PR18 legacy receipt only title", error_code="FULLTEXT_INCOMPLETE", error="PR18 receipt only incomplete paper reason")
        (source_root / relative).write_text(json.dumps(payload))
        self.assertEqual(legacy.VALIDATOR.validate_task_workspace(source_root), [])
        shutil.copytree(source_root / "attempts/fetch_paper_001", fixture.case / "attempts/fetch_paper_001")
        task["status"] = "failed"
        attempt["contract_version"] = version
        if version == 7:
            attempt["executor"] = {"mode": "coordinator", "execution_id": "pr18-failed-paper"}
        if registered_hash:
            attempt["result_sha256"] = hashlib.sha256((fixture.case / relative).read_bytes()).hexdigest()
        state = fixture.read_state()
        state["tasks"]["fetch:paper_001"] = task
        state["documents"]["paper_001"] = {
            "doc_type": "paper", "doc_id": "NPL:paper_001", "task_key": "fetch:paper_001",
            "f_status": "partial", "selected_f_attempt": None, "selected_result_file": None,
        }
        fixture.write_state(state)
        return relative, copy.deepcopy(task), (fixture.case / relative).read_bytes()

    def _start_report(self, fixture, *, success=True):
        return fixture.run_action("start", {
            "agent": "report", "executor": {"mode": "coordinator", "execution_id": "pr18-disclosure-report"},
        }, success=success)

    def _report_cli(self, fixture, dispatch, mode):
        return subprocess.run([
            "python3", str(fixture.checkout / "scripts/prepare_report_result.py"),
            "--task", str(fixture.case), "--task-key", dispatch["task_key"],
            "--attempt-id", dispatch["attempt_id"], mode,
        ], capture_output=True, text=True, check=False)

    def _write_report_using_dispatch_only(self, fixture, dispatch):
        # The specialist receives this object; it does not read state or the
        # coordinator's staging manifest to discover mandatory failure facts.
        papers = dispatch["role_io"]["failure_disclosure"]["papers"]
        lines = ["# Report", "", "## 新颖性", "当前选定材料未证明完整公开。", "", "## 创造性", "当前证据不足以支持驳回。", "", "## 检索", "", "### 论文全文获取失败清单", "", "|论文|状态|失败原因|原始记录|", "|---|---|---|---|"]
        for paper in papers:
            pointers = " / ".join(paper[key] for key in ("f_result_file", "h_result_file") if isinstance(paper.get(key), str))
            lines.append(f"|{paper['title']}|{paper['status']}|{paper['failure_reason']}|{pointers}|")
        follow_up = dispatch["follow_up_search"]
        if follow_up["required"]:
            payload = {
                "required": True, "reason": follow_up["reason"],
                "suggestions": [{"target_features": dispatch["target_features"], "search_purpose": "supplementary patent search", "query_zh": "TACD:((区域 OR 地区) S 碳排放)", "query_en": "TACD:((regional OR area) 2W carbon)"}],
            }
            relative = dispatch["attempt_dir"] + "/follow-up.json"
            (fixture.case / relative).write_text(json.dumps(payload))
            prepared = subprocess.run([
                "python3", str(fixture.checkout / "scripts/prepare_report_manifest.py"),
                "--workspace-root", str(fixture.case), "--attempt-id", dispatch["attempt_id"],
                "--current-evidence", "--follow-up-file", relative,
            ], capture_output=True, text=True, check=False)
            self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
            suggestion = payload["suggestions"][0]
            lines.extend(["", "### 后续检索建议", "", "#### " + suggestion["search_purpose"], "目标特征：" + "、".join(suggestion["target_features"]), "中文检索式：", "```text", suggestion["query_zh"], "```", "英文检索式：", "```text", suggestion["query_en"], "```"])
        from scripts import report_semantics
        projection = dispatch["role_io"]["report_semantics"]
        lines.extend(["", report_semantics.evidence_markdown(projection), "", report_semantics.conclusion_markdown(projection), "", "<!-- REPORT_END -->", ""])
        (fixture.case / dispatch["draft_file"]).write_text("\n".join(lines))

    def test_legacy_failure_dispatch_supports_report_without_rewriting_old_attempt(self):
        fixture = self._case_with_judge()
        relative, original_task, original_result = self._install_failed_paper(fixture)
        dispatch = self._start_report(fixture)["dispatch"]
        failure = dispatch["role_io"]["failure_disclosure"]
        self.assertEqual(len(failure["papers"]), 1)
        self.assertEqual(failure["papers"][0]["title"], "PR18 legacy receipt only title")
        self.assertEqual(failure["papers"][0]["failure_reason"], "PR18 receipt only incomplete paper reason")
        inputs = {item["path"]: item for item in failure["inputs"]}
        self.assertEqual(inputs[relative]["sha256"], hashlib.sha256(original_result).hexdigest())
        self.assertIsNone(inputs[relative]["registered_sha256"])
        self.assertEqual(inputs[relative]["contract_version"], 6)
        self.assertIn(relative, dispatch["input_files"])
        self.assertNotIn(relative, [item["path"] for item in dispatch["selected_evidence_results"]])
        self.assertNotIn(dispatch["manifest_file"], dispatch["input_files"])
        self._write_report_using_dispatch_only(fixture, dispatch)
        checked = self._report_cli(fixture, dispatch, "check")
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertEqual(json.loads(checked.stdout)["status"], "valid")
        published = self._report_cli(fixture, dispatch, "publish")
        self.assertEqual(published.returncode, 0, published.stdout + published.stderr)
        accepted = fixture.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]})
        self.assertEqual(accepted["status"], "accepted")
        self.assertEqual(fixture.read_state()["tasks"]["fetch:paper_001"], original_task)
        self.assertEqual((fixture.case / relative).read_bytes(), original_result)
        # Manifest inspection here verifies publication; it is not used to
        # construct any Report text or discover the failed-paper list.
        final_manifest = json.loads((fixture.case / dispatch["output_file"]).with_name("report.json").read_text())
        self.assertNotIn(relative, [item["path"] for item in final_manifest["selected_evidence_manifest"]])
        self.assertEqual(final_manifest["failed_paper_fulltexts"], failure["papers"])

    def test_missing_v7_and_mismatched_legacy_registered_hashes_reject_report_start(self):
        fixture = self._case_with_judge()
        self._install_failed_paper(fixture, version=7)
        before = fixture.state_path.read_bytes()
        rejected = self._start_report(fixture, success=False)
        self.assertIn("SHA-256", rejected["error"] + rejected["stdout"])
        self.assertEqual(fixture.state_path.read_bytes(), before)
        state = fixture.read_state()
        attempt = state["tasks"]["fetch:paper_001"]["attempts"][0]
        attempt.update(contract_version=6, result_sha256="0" * 64)
        fixture.write_state(state)
        before = fixture.state_path.read_bytes()
        rejected = self._start_report(fixture, success=False)
        self.assertIn("SHA-256", rejected["error"] + rejected["stdout"])
        self.assertEqual(fixture.state_path.read_bytes(), before)

    def test_selected_pscreen_remains_evidence_when_also_a_failure_source(self):
        fixture = self._case_with_judge()
        relative, _task, _bytes = self._install_failed_paper(fixture)
        screen_relative = "attempts/pscreen_failure_source/attempt_001/result.json"
        screen_path = fixture.case / screen_relative
        screen_path.parent.mkdir(parents=True)
        screen_path.write_text(json.dumps({
            "task_key": "pscreen:failure_source", "attempt_id": "attempt_001",
            "need_fulltext": [{"external_doc_id": "paper_001", "matched_features": []}],
        }))
        state = fixture.read_state()
        state["tasks"]["pscreen:failure_source"] = {
            "agent": "pscreen", "status": "completed", "selected_attempt": "attempt_001",
            "attempts": [{"attempt_id": "attempt_001", "status": "completed", "contract_version": 6,
                          "output_file": screen_relative, "result_sha256": hashlib.sha256(screen_path.read_bytes()).hexdigest()}],
        }
        payload = json.loads((fixture.case / relative).read_text())
        payload["h_result_file"] = screen_relative
        (fixture.case / relative).write_text(json.dumps(payload))
        fixture.write_state(state)
        dispatch = self._start_report(fixture)["dispatch"]
        bound = [item for item in dispatch["role_io"]["selected_inputs"] if item["path"] == screen_relative]
        self.assertEqual(len(bound), 1)
        self.assertEqual(bound[0]["kind"], "pscreen")
        disclosure = dispatch["role_io"]["failure_disclosure"]
        self.assertIn(screen_relative, [item["path"] for item in disclosure["inputs"]])
        evidence = {item["path"]: item for item in dispatch["selected_evidence_results"]}
        self.assertEqual(evidence[screen_relative]["kind"], "pscreen")
        self.assertNotIn(relative, evidence)
        self._write_report_using_dispatch_only(fixture, dispatch)
        checked = self._report_cli(fixture, dispatch, "check")
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)

        before = fixture.state_path.read_bytes()
        screen_path.write_text(json.dumps({"need_fulltext": [], "changed_after_dispatch": True}))
        rejected = self._report_cli(fixture, dispatch, "check")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("SHA-256", rejected.stdout + rejected.stderr)
        self.assertEqual(fixture.state_path.read_bytes(), before)

    def test_after_dispatch_legacy_and_v7_failure_byte_tampering_is_rejected(self):
        for version, registered_hash in ((6, False), (7, True)):
            with self.subTest(contract_version=version):
                fixture = self._case_with_judge()
                relative, _task, _bytes = self._install_failed_paper(fixture, version=version, registered_hash=registered_hash)
                dispatch = self._start_report(fixture)["dispatch"]
                self._write_report_using_dispatch_only(fixture, dispatch)
                state_before = fixture.state_path.read_bytes()
                manifest_before = (fixture.case / dispatch["manifest_file"]).read_bytes()
                fetched = json.loads((fixture.case / relative).read_text())
                fetched["error"] = "Changed failure after the frozen dispatch"
                (fixture.case / relative).write_text(json.dumps(fetched))
                for mode in ("check", "publish"):
                    rejected = self._report_cli(fixture, dispatch, mode)
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertRegex(rejected.stdout + rejected.stderr, "SHA-256|changed bytes|changed after dispatch")
                manifest_gate = subprocess.run([
                    "python3", str(fixture.checkout / "scripts/prepare_report_manifest.py"),
                    "--workspace-root", str(fixture.case), "--attempt-id", dispatch["attempt_id"], "--current-evidence",
                ], capture_output=True, text=True, check=False)
                self.assertEqual(manifest_gate.returncode, 2, manifest_gate.stdout + manifest_gate.stderr)
                self.assertIn("report manifest gate blocked:", manifest_gate.stderr)
                self.assertNotIn("Traceback", manifest_gate.stderr)
                fixture.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]}, success=False)
                self.assertEqual(fixture.state_path.read_bytes(), state_before)
                self.assertEqual((fixture.case / dispatch["manifest_file"]).read_bytes(), manifest_before)
                self.assertFalse((fixture.case / dispatch["output_file"]).exists())

    def test_frozen_failure_facts_and_missing_output_cannot_change_after_dispatch(self):
        fixture = self._case_with_judge()
        self._install_failed_paper(fixture)
        missing_relative = "attempts/fetch_missing_paper/attempt_001/result.json"
        state = fixture.read_state()
        state["tasks"]["fetch_missing_paper"] = {
            "agent": "fetch", "status": "failed", "selected_attempt": None,
            "attempts": [{"attempt_id": "attempt_001", "status": "failed", "contract_version": 6, "output_file": missing_relative}],
        }
        state["documents"]["missing_paper"] = {
            "doc_type": "paper", "task_key": "fetch_missing_paper", "f_status": "failed",
            "title": "Missing output paper", "reason": "No terminal result was produced",
        }
        fixture.write_state(state)
        dispatch = self._start_report(fixture)["dispatch"]
        papers = dispatch["role_io"]["failure_disclosure"]["papers"]
        missing = next(item for item in papers if item["registered_f_output_file"] == missing_relative)
        self.assertIsNone(missing["f_result_file"])
        self.assertEqual(missing["result_availability"], "missing")
        self._write_report_using_dispatch_only(fixture, dispatch)
        before = fixture.state_path.read_bytes()
        manifest_before = (fixture.case / dispatch["manifest_file"]).read_bytes()
        for field in ("title", "failure_reason"):
            changed = json.loads(before)
            attempt = changed["tasks"][dispatch["task_key"]]["attempts"][-1]
            attempt["role_io"]["failure_disclosure"]["papers"][0][field] = "Unregistered coordinator rewrite"
            fixture.write_state(changed)
            tampered_state = fixture.state_path.read_bytes()
            for mode in ("check", "publish"):
                rejected = self._report_cli(fixture, dispatch, mode)
                self.assertNotEqual(rejected.returncode, 0)
            fixture.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]}, success=False)
            self.assertEqual(fixture.state_path.read_bytes(), tampered_state)
            self.assertEqual((fixture.case / dispatch["manifest_file"]).read_bytes(), manifest_before)
            fixture.state_path.write_bytes(before)
        output = fixture.case / missing_relative
        output.parent.mkdir(parents=True)
        output.write_text(json.dumps({"mode": "paper_doi", "status": "partial", "title": "Newly appeared receipt title", "doc_id": "NPL:missing_paper", "error": "Newly appeared receipt reason"}))
        for mode in ("check", "publish"):
            rejected = self._report_cli(fixture, dispatch, mode)
            self.assertNotEqual(rejected.returncode, 0)
        fixture.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]}, success=False)
        self.assertEqual(fixture.state_path.read_bytes(), before)
        self.assertEqual((fixture.case / dispatch["manifest_file"]).read_bytes(), manifest_before)
        self.assertFalse((fixture.case / dispatch["output_file"]).exists())

    def test_historical_report_prelaunch_proof_survives_a_later_unrelated_failure(self):
        fixture = self._case_with_judge()
        relative, _task, original_bytes = self._install_failed_paper(fixture)
        missing_relative = "attempts/historical_missing_paper/attempt_001/result.json"
        state = fixture.read_state()
        state["tasks"]["historical_missing_paper"] = {
            "agent": "fetch", "status": "failed", "selected_attempt": None,
            "attempts": [{"attempt_id": "attempt_001", "status": "failed", "contract_version": 6, "output_file": missing_relative}],
        }
        state["documents"]["historical_missing_paper"] = {
            "doc_type": "paper", "task_key": "historical_missing_paper", "f_status": "failed",
            "title": "Historical missing result", "reason": "No result was produced",
        }
        fixture.write_state(state)
        dispatch = fixture.run_action("start", {
            "agent": "report", "executor": {"mode": "specialist", "execution_id": "pr18-history-proof"},
        })["dispatch"]
        fixture.run_action("intervene", {
            "kind": "end_prelaunch_execution", "task_key": dispatch["task_key"],
            "attempt_id": dispatch["attempt_id"], "execution_id": "pr18-history-proof",
            "failure_code": "native_launch_failed", "reason": "Native execution never started.",
            "runtime_not_started": True, "provider_calls_not_started": True,
        })
        spec = importlib.util.spec_from_file_location("pr18_historical_report_updater", fixture.checkout / "scripts/update_workflow_state.py")
        updater = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(updater)
        state = fixture.read_state()
        task = state["tasks"][dispatch["task_key"]]
        attempt = task["attempts"][-1]
        proof = updater.validate_prelaunch_v7_failure_proof(fixture.state_path, state, dispatch["task_key"], task, attempt)
        state["documents"]["later_failed_paper"] = {
            "doc_type": "paper", "title": "Later independent failure", "f_status": "abandoned",
            "reason": "user_declined_manual_fulltext",
        }
        fixture.write_state(state)
        self.assertEqual(updater.validate_prelaunch_v7_failure_proof(fixture.state_path, state, dispatch["task_key"], task, attempt), proof)
        with self.assertRaisesRegex(ValueError, "failure disclosure changed"):
            updater.WORKFLOW_V7.validate_frozen_io(fixture.case, state, attempt)
        rewritten = copy.deepcopy(state)
        rewritten["tasks"]["fetch:paper_001"]["attempts"][0]["contract_version"] = 7
        rewritten_task = rewritten["tasks"][dispatch["task_key"]]
        with self.assertRaises(ValueError):
            updater.validate_prelaunch_v7_failure_proof(fixture.state_path, rewritten, dispatch["task_key"], rewritten_task, rewritten_task["attempts"][-1])
        (fixture.case / relative).write_text("{}")
        with self.assertRaises(ValueError):
            updater.validate_prelaunch_v7_failure_proof(fixture.state_path, state, dispatch["task_key"], task, attempt)
        (fixture.case / relative).write_bytes(original_bytes)
        missing_output = fixture.case / missing_relative
        missing_output.parent.mkdir(parents=True)
        missing_output.write_text("{}")
        with self.assertRaises(ValueError):
            updater.validate_prelaunch_v7_failure_proof(fixture.state_path, state, dispatch["task_key"], task, attempt)


if __name__ == "__main__":
    unittest.main()
