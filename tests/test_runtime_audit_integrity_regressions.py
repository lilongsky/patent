"""Semantic regression of root delivery, source identity, obligations and recovery."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

from tests import test_coordinator_v7_retrieval as retrieval
from tests import test_pr18_review_regressions as report_fixtures
from scripts import report_semantics

ROOT = Path(__file__).resolve().parents[1]


def load(leaf):
    spec = importlib.util.spec_from_file_location("audit_integrity_" + leaf.replace(".", "_"), ROOT / "scripts" / leaf)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_report_rejects_opposite_conclusion_and_missing_single_claim_evidence_without_state_change():
    helper = report_fixtures.PR18ReviewRegressions("runTest")
    case = helper._case_with_judge()
    try:
        dispatch = case.run_action("start", {"agent": "report", "executor": {"mode": "coordinator", "execution_id": "semantic-report-negative"}})["dispatch"]
        helper._write_report_using_dispatch_only(case, dispatch)
        draft = case.case / dispatch["draft_file"]
        valid_text = draft.read_text()
        validator = load("validate_workflow_contract.py")
        # Different semantic failures are independent; valid control uses the
        # same frozen attempt and has no alternative source selection.
        mutations = [valid_text.replace("案件结论：建议授权", "案件结论：建议驳回"),
            valid_text.replace(next(line for line in valid_text.splitlines() if line.startswith("|1|F1|")) + "\n", "", 1),
            valid_text.replace("<!-- REPORT_END -->", "## 追加意见\n\n案件结论：建议驳回\n\n<!-- REPORT_END -->"),
            valid_text.replace("<!-- REPORT_END -->", "## 最终结论\n\n案件结论：建议驳回\n\n<!-- REPORT_END -->")]
        assert len(set(mutations)) == 4 and all(value != valid_text for value in mutations)
        original_state = case.state_path.read_bytes()
        originals = {case.case / item["path"]: (case.case / item["path"]).read_bytes() for item in dispatch["selected_inputs"]}
        for text in mutations:
            draft.write_text(text)
            for mode in ("check", "publish"):
                rejected = helper._report_cli(case, dispatch, mode)
                assert rejected.returncode != 0, rejected.stdout + rejected.stderr
            assert case.state_path.read_bytes() == original_state
            assert not (case.case / dispatch["output_file"]).exists()
            assert not (case.case / "report.md").exists()
            for path, data in originals.items():
                assert path.read_bytes() == data
        draft.write_text(valid_text)
        for mode in ("check", "publish"):
            result = helper._report_cli(case, dispatch, mode)
            assert result.returncode == 0, result.stdout + result.stderr
        assert case.run_action("accept", {"task_key": "report", "attempt_id": dispatch["attempt_id"]})["status"] == "accepted"
    finally:
        helper.doCleanups()


def test_new_report_cannot_drop_manifest_projection_or_impersonate_another_attempt():
    helper = report_fixtures.PR18ReviewRegressions("runTest")
    case = helper._case_with_judge()
    try:
        dispatch = case.run_action("start", {"agent": "report", "executor": {"mode": "coordinator", "execution_id": "semantic-manifest-negative"}})["dispatch"]
        helper._write_report_using_dispatch_only(case, dispatch)
        manifest = case.case / dispatch["manifest_file"]
        original_manifest = manifest.read_bytes()
        original_state = case.state_path.read_bytes()
        originals = {case.case / item["path"]: (case.case / item["path"]).read_bytes() for item in dispatch["selected_inputs"]}
        for mutation in ("missing_manifest", "removed_projection", "different_attempt"):
            changed = json.loads(original_manifest)
            if mutation == "missing_manifest":
                manifest.unlink()
            elif mutation == "removed_projection":
                for key in ("attempt_id", "report_semantics", "report_validation_context"):
                    changed.pop(key, None)
                manifest.write_text(json.dumps(changed))
            else:
                changed["attempt_id"] = "attempt_999"
                manifest.write_text(json.dumps(changed))
            for mode in ("check", "publish"):
                assert helper._report_cli(case, dispatch, mode).returncode != 0
            assert case.state_path.read_bytes() == original_state
            assert not (case.case / dispatch["output_file"]).exists()
            for path, data in originals.items():
                assert path.read_bytes() == data
            manifest.write_bytes(original_manifest)
        assert helper._report_cli(case, dispatch, "check").returncode == 0
    finally:
        helper.doCleanups()


def test_judge_report_refresh_validates_historical_frozen_inputs_and_preserves_old_bytes():
    def check(case, *_unused):
        before = case.read_state()
        old = before["tasks"]["report"]["attempts"][-1]
        output = case.case / old["output_file"]
        originals = {output: output.read_bytes(), output.with_name("report.json"): output.with_name("report.json").read_bytes()}
        judge = before["tasks"]["judge"]["attempts"][-1]
        donor = json.loads((case.case / judge["output_file"]).read_text())
        for key in ("report", "judge"):
            case.run_action("intervene", {"kind": "reopen_selection", "task_key": key, "reason": "Refresh wording against identical frozen evidence."})
        dispatch = case.run_action("start", {"agent": "judge", "executor": {"mode": "coordinator", "execution_id": "refresh-legal-conclusion"}})["dispatch"]
        attempt = case.read_state()["tasks"]["judge"]["attempts"][-1]
        donor.update(task_key="judge", attempt_id=dispatch["attempt_id"], novelty_conclusion="The same immutable record leaves essential claim features missing; novelty rejection remains unsupported.", inventive_step_conclusion="The same evidence supplies no supported combination establishing an inventive step rejection.")
        donor["input_manifest"] = [{"path": path, "sha256": digest(case.case / path)} for path in attempt["input_files"]]
        donor["evidence_manifest"] = donor["input_manifest"]
        (case.case / attempt["attempt_dir"] / "result.preflight.json").write_text(json.dumps(donor))
        case.run_prepare_result("judge", dispatch["attempt_id"], "publish")
        case.run_action("accept", {"task_key": "judge", "attempt_id": dispatch["attempt_id"]})
        case.complete_selected_report()
        assert case.run_action("settle", {"full_completion": True})["status"] == "full_complete"
        assert load("validate_workflow_contract.py").validate_task_workspace(case.case) == []
        for path, data in originals.items():
            assert path.read_bytes() == data
    retrieval._run_v7_retrieval_scenario(after_novelty_completion=check)


def test_old_report_io_validates_original_support_fetch_after_current_support_changes():
    helper = report_fixtures.PR18ReviewRegressions("runTest")
    case = helper._case_with_judge()
    try:
        # Register the exact reviewed snapshot support bytes as a legacy input.
        state = case.read_state()
        support_id = "append-search-report"
        key = "fetch_support_" + support_id
        relative = f"attempts/{key}/attempt_001/result.json"
        support_result = json.loads((case.case / relative).read_text())
        fulltext = support_result["file_path"]
        state["tasks"][key] = {"agent": "fetch", "status": "completed", "selected_attempt": "attempt_001", "mode": "review_support_document",
            "attempts": [{"attempt_id": "attempt_001", "status": "completed", "contract_version": 6, "attempt_dir": str(Path(relative).parent),
                "output_file": relative, "result_sha256": digest(case.case / relative), "artifact_files": [fulltext], "input_files": [], "mode": "review_support_document"}]}
        state["review_support_documents"][support_id] = {"classification": "review_support", "title": support_result["title"], "task_key": key,
            "selected_attempt": "attempt_001", "result_file": relative, "result_sha256": digest(case.case / relative), "fulltext_file": fulltext, "fulltext_sha256": digest(case.case / fulltext)}
        case.write_state(state)
        dispatch = case.run_action("start", {"agent": "report", "executor": {"mode": "coordinator", "execution_id": "historical-original-support"}})["dispatch"]
        # Emulate a registered v7 I/O contract from before context/projection
        # existed. Its original input receipts and immutable output hashes stay.
        state = case.read_state()
        attempt = state["tasks"]["report"]["attempts"][-1]
        for field in ("report_validation_context", "report_semantics"):
            attempt["role_io"].pop(field)
        case.write_state(state)
        helper._write_report_using_dispatch_only(case, dispatch)
        draft = case.case / dispatch["draft_file"]
        draft.write_text(draft.read_text().replace("## 新颖性", "## 用户审查辅助材料\n\n" + support_result["title"] + "：" + fulltext + "\n\n## 新颖性", 1))
        for mode in ("check", "publish"):
            result = helper._report_cli(case, dispatch, mode)
            assert result.returncode == 0, result.stdout + result.stderr
        case.run_action("accept", {"task_key": "report", "attempt_id": dispatch["attempt_id"]})
        report = case.case / dispatch["output_file"]
        manifest = report.with_name("report.json")
        old_artifacts = {report: report.read_bytes(), manifest: manifest.read_bytes()}
        case.run_action("intervene", {"kind": "reopen_selection", "task_key": "report", "reason": "Refresh the selected support independently."})
        state = case.read_state()
        support_id, pointer = next(iter(state["review_support_documents"].items()))
        key = pointer["task_key"]
        task = state["tasks"][key]
        old = next(a for a in task["attempts"] if a["attempt_id"] == task["selected_attempt"])
        result = json.loads((case.case / old["output_file"]).read_text())
        new = copy.deepcopy(old)
        new.update(attempt_id="attempt_002", attempt_dir=f"attempts/{key}/attempt_002", output_file=f"attempts/{key}/attempt_002/result.json", artifact_files=[f"attempts/{key}/attempt_002/fulltext.md"])
        full = case.case / new["artifact_files"][0]
        full.parent.mkdir()
        full.write_text("# Refreshed support\n" + (case.case / pointer["fulltext_file"]).read_text())
        result.update(attempt_id="attempt_002", file_path=new["artifact_files"][0], char_count=len(full.read_text()))
        output = case.case / new["output_file"]
        output.write_text(json.dumps(result))
        new["result_sha256"] = digest(output)
        task["attempts"].append(new)
        task["selected_attempt"] = "attempt_002"
        pointer.update(selected_attempt="attempt_002", result_file=new["output_file"], result_sha256=digest(output), fulltext_file=result["file_path"], fulltext_sha256=digest(full))
        # A later explicitly incomplete search outcome was absent from the
        # old registered I/O; it must not recompute that immutable follow-up gate.
        state.setdefault("search_loops", {})["gap_search"] = {"status": "failed", "termination_reason": "max_rounds_with_incomplete_coverage"}
        case.write_state(state)
        before = case.state_path.read_bytes()
        validator = load("validate_workflow_contract.py")
        def errors():
            values = []
            validator.validate_report_markdown(report, values, state=case.read_state(), task_dir=case.case, strict=True)
            return values
        assert errors() == []
        # The manifest itself is still registered, and cannot self-select new
        # support bytes even if its content remains internally consistent.
        changed = json.loads(old_artifacts[manifest])
        changed["review_support_manifest"][0].update(path=result["file_path"], sha256=digest(full))
        manifest.write_text(json.dumps(changed))
        assert errors()
        assert case.state_path.read_bytes() == before
        manifest.write_bytes(old_artifacts[manifest])
        assert errors() == []
        for path, content in old_artifacts.items():
            assert path.read_bytes() == content
    finally:
        helper.doCleanups()


def test_checkpoint_rejects_real_replace_before_commit_kill_and_recovers_exact_bytes(tmp_path):
    root = tmp_path / "CN123A"
    root.mkdir()
    state_path = root / "workflow_state.json"
    state = {"revision": 0, "tasks": {}, "running_tasks": []}
    state_path.write_text(json.dumps(state) + "\n")
    original = state_path.read_bytes()
    barrier = tmp_path / "replaced"
    program = '''import importlib.util, json, pathlib, sys, time
p=pathlib.Path(sys.argv[1]); b=pathlib.Path(sys.argv[2]); u=pathlib.Path(sys.argv[3])
s=importlib.util.spec_from_file_location("kill_writer",u); m=importlib.util.module_from_spec(s); s.loader.exec_module(m)
real=m.os.replace
def replace(src,dst,**kw):
 r=real(src,dst,**kw)
 if pathlib.Path(dst).name=="workflow_state.json":
  b.write_text("replace completed before commit")
  while True:time.sleep(.01)
 return r
m.os.replace=replace
state=json.loads(p.read_text()); state["revision"]=1
m._write_state(p,state)
'''
    process = subprocess.Popen([sys.executable, "-c", program, str(state_path), str(barrier), str(ROOT / "scripts/update_workflow_state.py")])
    try:
        deadline = time.monotonic() + 10
        while not barrier.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(.01)
        assert barrier.exists()
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=5)
        assert json.loads(state_path.read_text())["revision"] == 1
        before_check = {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()}
        cli = subprocess.run([sys.executable, str(ROOT / "scripts/recovery_checkpoint.py"), "--workspace-root", str(root)], capture_output=True, text=True)
        receipt = json.loads(cli.stdout)
        assert cli.returncode == 2 and receipt["status"] == "manual_recovery_required"
        assert "recovery is pending" in receipt["reason"]
        assert {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()} == before_check
        updater = load("update_workflow_state.py")
        updater.recover_state(state_path)
        assert state_path.read_bytes() == original
        assert load("recovery_checkpoint.py").recovery_decision(root)["revision"] == 0
        updater._write_state(state_path, {**state, "revision": 1})
        normal = load("recovery_checkpoint.py").recovery_decision(root)
        assert normal["status"] == "ready" and normal["revision"] == 1
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


class _ScenarioComplete(Exception):
    pass


def test_duplicate_publication_closes_only_its_own_selected_source_and_rejects_changed_source_hash():
    original = retrieval.ACCEPTANCE.CoordinatorV7AcceptanceTest.run_action
    handled = False
    def hook(case, action, payload=None, *, success=True):
        nonlocal handled
        payload = payload or {}
        if not handled and action == "intervene" and payload.get("kind") == "close_round" and payload.get("round_id") == "round_001":
            handled = True
            state = case.read_state()
            fetch_key = next(k for k, v in state["tasks"].items() if v.get("agent") == "fetch" and v.get("mode") == "candidate_document")
            old_fetch = state["tasks"][fetch_key]["attempts"][-1]
            old_result = json.loads((case.case / old_fetch["output_file"]).read_text())
            compare_key = next(k for k, v in state["tasks"].items() if v.get("agent") == "compare")
            donor = json.loads((case.case / state["tasks"][compare_key]["attempts"][-1]["output_file"]).read_text())
            source = case.case / "separate-user-reference.md"
            source.write_text("# User cited publication\nCN100001A\n")
            candidate = original(case, "register-material", {"source": str(source), "source_kind": "file", "source_type": "user", "purposes": ["document_review"], "requested_actions": ["fetch", "compare"], "required_by": "user_explicit_all"})["candidate_ids"][0]
            dispatch = original(case, "start", {"agent": "fetch", "candidate_id": candidate, "purpose": "document_review", "executor": {"mode": "coordinator", "execution_id": "duplicate-source-user-fetch"}})["dispatch"]
            attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1]
            result = copy.deepcopy(old_result)
            result.update(task_key=dispatch["task_key"], attempt_id=dispatch["attempt_id"], file_path=attempt["fulltext_output_file"], source=attempt["source"], purpose="document_review")
            (case.case / attempt["fulltext_output_file"]).write_bytes((case.case / old_result["file_path"]).read_bytes())
            (case.case / attempt["output_file"]).write_text(json.dumps(result))
            original(case, "accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]})
            original(case, "intervene", {"kind": "resolve_identity", "candidate_id": candidate, "reason": "Exact separate Fetch verifies this user source.", "verification": {"status": "verified", "resolved_identity": {"kind": "publication_number", "value": "CN100001A"}, "publication_date_status": "verified", "publication_date": result["publication_date"], "evidence_path": attempt["output_file"], "evidence_sha256": digest(case.case / attempt["output_file"]), "source": "selected Fetch", "observed_at": "2026-10-04T00:00:00Z"}})
            compare = original(case, "start", {"agent": "compare", "candidate_id": candidate, "executor": {"mode": "coordinator", "execution_id": "duplicate-source-user-compare"}})["dispatch"]
            c_attempt = case.read_state()["tasks"][compare["task_key"]]["attempts"][-1]
            donor.update(task_key=compare["task_key"], attempt_id=compare["attempt_id"], a_result_file=compare["output_file"], source_round_id=None, search_goal=None, source=attempt["source"], purpose="document_review", selected_fulltext_file=attempt["fulltext_output_file"])
            (case.case / c_attempt["attempt_dir"] / "result.preflight.json").write_text(json.dumps(donor))
            case.run_prepare_result(compare["task_key"], compare["attempt_id"], "publish")
            original(case, "accept", {"task_key": compare["task_key"], "attempt_id": compare["attempt_id"]})
            state = case.read_state()
            saved = case.state_path.read_bytes()
            artifacts = {case.case / a["output_file"]: (case.case / a["output_file"]).read_bytes() for t in state["tasks"].values() for a in t.get("attempts", []) if a.get("status") == "completed"}
            # A globally matching user Fetch cannot rescue either a wrong
            # retrieval round or the wrong selected screening bytes.
            for wrong in ("round", "hash"):
                changed = copy.deepcopy(state)
                a = changed["tasks"][fetch_key]["attempts"][-1]
                if wrong == "round":
                    a["source"]["source_round_id"] = "round_wrong"
                else:
                    next(b for b in a["selected_inputs"] if b["kind"] == "screen")["sha256"] = "0" * 64
                case.write_state(changed)
                before = case.state_path.read_bytes()
                original(case, action, payload, success=False)
                assert case.state_path.read_bytes() == before
                for path, data in artifacts.items():
                    assert path.read_bytes() == data
                case.state_path.write_bytes(saved)
            assert original(case, action, payload)["status"] == "round_closed"
            final = case.read_state()
            assert final["rounds"]["round_001"]["status"] == "completed"
            for suffix in ("fetch", "compare"):
                assert final["coordination"]["obligations"][f"obl_{candidate}_{suffix}"]["status"] == "fulfilled"
            for path, data in artifacts.items():
                assert path.read_bytes() == data
            raise _ScenarioComplete
        return original(case, action, payload, success=success)
    with patch.object(retrieval.ACCEPTANCE.CoordinatorV7AcceptanceTest, "run_action", hook):
        try:
            retrieval._run_v7_retrieval_scenario()
        except _ScenarioComplete:
            pass
    assert handled


def test_required_fetch_failure_ends_source_honestly_and_retains_required_work():
    original = retrieval.ACCEPTANCE.CoordinatorV7AcceptanceTest.run_action
    handled = False
    def hook(case, action, payload=None, *, success=True):
        nonlocal handled
        payload = payload or {}
        if action == "register-material" and payload.get("source") == "CN100001A":
            payload = {**payload, "required_by": "user_explicit_all"}
        if not handled and action == "accept" and str(payload.get("task_key", "")).startswith("fetch_candidate_"):
            handled = True
            state = case.read_state()
            key, aid = payload["task_key"], payload["attempt_id"]
            attempt = state["tasks"][key]["attempts"][-1]
            path = case.case / attempt["output_file"]
            result = json.loads(path.read_text())
            result.update(status="failed", method="epo_mcp", file_path=None, char_count=0, attempts=[{"source": "epo_mcp", "status": "failed", "error": "provider service unavailable"}], error_code="SERVICE_UNAVAILABLE", error="Typed service failure prevents source acquisition.", identity_check={"status": "unverified"}, publication_date_status="unavailable", publication_date_evidence=None, fulltext_sha256=None)
            result.pop("publication_date", None)
            path.write_text(json.dumps(result))
            original(case, "intervene", {"kind": "end_local_execution", "task_key": key, "attempt_id": aid, "terminal_status": "failed", "failure_code": "SERVICE_UNAVAILABLE", "reason": "Source acquisition has a validated terminal failure."})
            failed_bytes = path.read_bytes()
            candidate = attempt["source"]["source_candidate_id"]
            saved_state = case.state_path.read_bytes()
            # Changed failure bytes cannot authorize source exhaustion.
            path.write_text(json.dumps({**result, "error": "unregistered changed failure"}))
            original(case, "intervene", {"kind": "close_round", "round_id": "round_001", "reason": "Exhaust the exact failed downstream source."}, success=False)
            assert case.state_path.read_bytes() == saved_state
            path.write_bytes(failed_bytes)
            closed = original(case, "intervene", {"kind": "close_round", "round_id": "round_001", "reason": "Exhaust the exact failed downstream source, preserving required user work."})
            assert closed["status"] == "round_closed"
            final = case.read_state()
            assert final["rounds"]["round_001"]["status"] == "failed"
            assert final["search_loops"]["novelty_search"]["coverage_complete"] is False
            assert final["coverage_gap_exists"] is True
            for suffix in ("fetch", "compare"):
                assert final["coordination"]["obligations"][f"obl_{candidate}_{suffix}"]["status"] != "fulfilled"
            assert original(case, "settle", {"full_completion": True})["status"] == "phase_result"
            assert not load("verify_case_completion.py").verify_case_completion(case.case)["valid"]
            assert path.read_bytes() == failed_bytes
            raise _ScenarioComplete
        return original(case, action, payload, success=success)
    with patch.object(retrieval.ACCEPTANCE.CoordinatorV7AcceptanceTest, "run_action", hook):
        try:
            retrieval._run_v7_retrieval_scenario()
        except _ScenarioComplete:
            pass
    assert handled


def test_standalone_completion_and_public_inspect_settle_share_explicit_obligations():
    def check(case, *_unused):
        registered = case.run_action("register-material", {"source": "CN198888A", "source_kind": "reference", "source_type": "user", "purposes": ["document_review"], "requested_actions": ["fetch", "compare"], "required_by": "user_explicit_all"})
        candidate = registered["candidate_ids"][0]
        case.run_action("intervene", {"kind": "reopen_selection", "task_key": "report", "reason": "Disclose still required user work."})
        # Even an explained user Fetch/Compare remains required for completion.
        for suffix in ("fetch", "compare"):
            case.run_action("intervene", {"kind": "explain_obligation", "obligation_id": f"obl_{candidate}_{suffix}", "reason": "Evidence availability remains unresolved."})
        case.complete_selected_report()
        before = case.state_path.read_bytes()
        completion = load("verify_case_completion.py").verify_case_completion(case.case)
        assert completion["valid"] is False
        assert any(error["code"] == "REQUIRED_OBLIGATIONS" for error in completion["errors"])
        inspected = case.run_action("inspect")
        assert not inspected["full_completion_ready"] and not inspected["user_tasks_fulfilled"]
        assert case.run_action("settle", {"full_completion": True})["status"] == "phase_result"
        assert case.state_path.read_bytes() == before
    retrieval._run_v7_retrieval_scenario(after_novelty_completion=check)


def test_failed_gap_fetch_hands_uncovered_features_to_next_source_without_fulfilling_user_obligations():
    from tests import test_coordinator_v7_gap_integration as gap_fixture
    original_action = retrieval.ACCEPTANCE.CoordinatorV7AcceptanceTest.run_action
    original_write = gap_fixture._write_json
    handled = False
    def write(path, value):
        if isinstance(value, dict) and str(value.get("task_key", "")).startswith("screen:") and value.get("round_id") == "round_002":
            value = copy.deepcopy(value)
            value["need_fulltext"] = [{"doc_id": "CN100007A", "doc_type": "patent", "source_round_id": "round_002", "search_goal": "gap_search", "d_result_file": str(path.with_name("result.json").relative_to(path.parents[3]))}]
        return original_write(path, value)
    def action(case, name, payload=None, *, success=True):
        nonlocal handled
        payload = payload or {}
        if not handled and name == "intervene" and payload.get("kind") == "close_round" and payload.get("round_id") == "round_002":
            handled = True
            candidate = original_action(case, "register-material", {"source": "CN100007A", "source_kind": "reference", "source_type": "retrieval", "source_round_id": "round_002", "purposes": ["gap_search"], "requested_actions": ["fetch", "compare"], "required_by": "user_explicit_all"})["candidate_ids"][0]
            dispatch = original_action(case, "start", {"agent": "fetch", "candidate_id": candidate, "purpose": "gap_search", "executor": {"mode": "coordinator", "execution_id": "gap-downstream-failure"}})["dispatch"]
            attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1]
            donor_task = next(t for t in case.read_state()["tasks"].values() if t.get("agent") == "fetch" and t.get("selected_attempt") and t.get("mode") == "candidate_document")
            donor_attempt = next(a for a in donor_task["attempts"] if a["attempt_id"] == donor_task["selected_attempt"])
            result = json.loads((case.case / donor_attempt["output_file"]).read_text())
            result.update(task_key=dispatch["task_key"], attempt_id=dispatch["attempt_id"], doc_id="CN100007A", source=attempt["source"], purpose="gap_search", status="failed", method="epo_mcp", file_path=None, char_count=0, attempts=[{"source": "epo_mcp", "status": "failed", "error": "service unavailable"}], error_code="SERVICE_UNAVAILABLE", error="No source fulltext was acquired.", identity_check={"status": "unverified"}, publication_date_status="unavailable", publication_date_evidence=None, fulltext_sha256=None)
            result.pop("publication_date", None)
            path = case.case / attempt["output_file"]
            path.write_text(json.dumps(result))
            original_action(case, "intervene", {"kind": "end_local_execution", "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"], "terminal_status": "failed", "failure_code": "SERVICE_UNAVAILABLE", "reason": "Exact gap candidate Fetch ended with typed failure."})
            before = path.read_bytes()
            validator = load("validate_workflow_contract.py")
            phase_errors = validator.validate_task_workspace(case.case)
            originals = {case.case / a["output_file"]: (case.case / a["output_file"]).read_bytes() for t in case.read_state()["tasks"].values() for a in t.get("attempts", []) if a.get("status") == "completed"}
            result = original_action(case, name, payload)
            assert result["gap_route_outcome"] == "advanced" and result["next_source"] == "paper"
            state = case.read_state()
            route = state["gap_source_routes"]["route_001"]
            assert route["source_progress"]["patent"] == "failed" and route["source_progress"]["paper"] == "running"
            assert route["remaining_feature_ids"] == ["F3"] and route["status"] == "running"
            assert state["coverage_gap_exists"] is True
            assert state["coordination"]["obligations"][f"obl_{candidate}_fetch"]["status"] != "fulfilled"
            assert state["coordination"]["obligations"][f"obl_{candidate}_compare"]["status"] != "fulfilled"
            assert path.read_bytes() == before
            # A reopened gap route keeps the older currently selected Judge
            # and Report stale until the next specialists complete. Closing a
            # failed source preserves those existing gates and historical bytes.
            assert validator.validate_task_workspace(case.case) == phase_errors
            assert not original_action(case, "inspect")["full_completion_ready"]
            assert original_action(case, "settle", {"full_completion": True})["status"] == "phase_result"
            for artifact, data in originals.items():
                assert artifact.read_bytes() == data
            raise _ScenarioComplete
        return original_action(case, name, payload, success=success)
    with patch.object(gap_fixture, "_write_json", write), patch.object(retrieval.ACCEPTANCE.CoordinatorV7AcceptanceTest, "run_action", action):
        try:
            retrieval._run_v7_retrieval_scenario(gap_fixture._complete_gap)
        except _ScenarioComplete:
            pass
    assert handled
