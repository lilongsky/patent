"""Real CLI admission and immutable handoff regression; agent outputs are controlled."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch

from tests import test_reply_repair_acceptance as repair
from tests import test_coordinator_v7_retrieval as retrieval
from tests.reply_test_helpers import rebuild_selection_binding

ROOT = Path(__file__).resolve().parents[1]


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cli(checkout, leaf, args, *, valid=True):
    result = subprocess.run([sys.executable, str(checkout / leaf), *map(str, args)], text=True, capture_output=True)
    assert (result.returncode == 0) is valid, result.stdout + result.stderr
    if not valid:
        return result
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return result.stdout


def copied(checkout, fixture, name="reply-case"):
    root = checkout / "workspace" / name
    shutil.copytree(fixture.root, root)
    return root


def test_standalone_and_v7_reply_fetch_use_exact_oa_context_and_reject_unlisted_publication(tmp_path):
    checkout = tmp_path / "checkout"
    shutil.copytree(ROOT / "scripts", checkout / "scripts")
    shutil.copytree(ROOT / ".agents/skills/fetch-document", checkout / ".agents/skills/fetch-document")
    shutil.copytree(ROOT / ".codex/result-templates", checkout / ".codex/result-templates")
    helper = repair.ReplyRepairAcceptanceTest()
    helper.setUp()
    try:
        repair.EVIDENCE.register_citations(helper.root, notice_round=3, expected_revision=0)
        (helper.root / "task_info.json").unlink()
        for version in (6, 7):
            root = copied(checkout, helper, f"reply-{version}")
            state_path = root / "workflow_state.json"
            state = json.loads(state_path.read_text())
            if version == 7:
                initial = load(checkout / "scripts/start_workflow_case.py", "reply_v7_route_initializer")._initial_state("CN2024000001A")
                initial.update(reply_rounds=state["reply_rounds"], tasks=state["tasks"], revision=state["revision"])
                state = initial
            else:
                state["contract_version"] = 6
            for task in state["tasks"].values():
                for attempt in task.get("attempts", []):
                    attempt["contract_version"] = 6
            state_path.write_text(json.dumps(state))
            before = state_path.read_bytes()
            args = ["--state", state_path, "--expected-revision", state["revision"], "--attempt-id", "attempt_001", "--mode", "comparative_docs", "--input-origin", "user_publication_id"]
            cli(checkout, "scripts/start_fetch_attempt.py", [*args, "--doc-id", "CN999999999A"], valid=False)
            assert state_path.read_bytes() == before
            dispatch = cli(checkout, "scripts/start_fetch_attempt.py", [*args, "--doc-id", "CN112527848A"])
            assert dispatch["contract_version"] == 6
            assert dispatch["reply_round_id"] == "oa_03_reply"
            assert dispatch["task_id"] == "CN2024000001A"
            assert "task_info.json" not in dispatch["input_files"]
            current = json.loads(state_path.read_text())
            attempt = current["tasks"][dispatch["task_key"]]["attempts"][0]
            assert attempt["reply_fetch_context"]["oa_citations_sha256"] == state["reply_rounds"]["oa_03_reply"]["oa_citations_sha256"]
            # A registered source cannot be retagged into a different OA round
            # or have its frozen dispatch inputs rewritten by a generic patch.
            task_root = f"/tasks/{dispatch['task_key']}"
            changed_context = copy.deepcopy(attempt["reply_fetch_context"])
            changed_context["reply_round_id"] = "oa_04_reply"
            mutations = [
                (task_root + "/reply_round_id", "oa_04_reply"),
                (task_root + "/attempts/0/reply_round_id", "oa_04_reply"),
                (task_root + "/attempts/0/reply_fetch_context", changed_context),
                (task_root + "/attempts/0/input_files", []),
                ("/running_tasks/0/input_files", []),
            ]
            for path, value in mutations:
                before_patch = state_path.read_bytes()
                cli(checkout, "scripts/update_workflow_state.py", ["--state", state_path, "--expected-revision", current["revision"],
                    "--ops-json", json.dumps([{"op": "replace", "path": path, "value": value}])], valid=False)
                assert state_path.read_bytes() == before_patch
            # Template generation also exercises the registered Fetch validator's
            # identity path with no root task_info.
            result_path = root / dispatch["output_file"]
            template = cli(checkout, ".agents/skills/fetch-document/scripts/validate_fetch_result.py", ["--workspace-root", root, "--result-file", result_path, "--mode", "comparative_docs", "--input-origin", "user_publication_id", "--task-key", dispatch["task_key"], "--attempt-id", "attempt_001", "--fulltext-output-file", dispatch["fulltext_output_file"], "--print-template"])
            assert template["task_id"] == "CN2024000001A"
            citation = root / state["reply_rounds"]["oa_03_reply"]["oa_citations_file"]
            citation.write_bytes(citation.read_bytes() + b" ")
            unchanged = state_path.read_bytes()
            cli(checkout, ".agents/skills/fetch-document/scripts/validate_fetch_result.py", ["--workspace-root", root, "--result-file", result_path, "--mode", "comparative_docs", "--input-origin", "user_publication_id", "--task-key", dispatch["task_key"], "--attempt-id", "attempt_001", "--fulltext-output-file", dispatch["fulltext_output_file"], "--print-template"], valid=False)
            assert state_path.read_bytes() == unchanged
    finally:
        helper.tearDown()


def test_standalone_task_info_has_verified_claims_and_explicit_unknown_bibliography():
    helper = repair.ReplyRepairAcceptanceTest()
    helper.setUp()
    try:
        (helper.root / "task_info.json").unlink()
        context = helper._start_recheck_feature()
        info = json.loads((helper.root / helper._round()["oa_task_info_file"]).read_text())
        assert info["claims"] == helper.fixture.claims
        assert info["identity_kind"] == "application_number"
        assert info["publication_number"] is None and info["patent_title"] is None
        assert info["date_boundary_status"] == "blocked"
        assert not (helper.root / "task_info.json").exists()
        assert info["bibliographic_source"]["result_sha256"] == helper._round()["selected_case_documents"]["original_publication"]["result_sha256"]
        assert context["reply_semantic_contract_version"] == 1
    finally:
        helper.tearDown()


def test_v7_proactive_fetch_extension_keeps_contract6_and_cannot_relabel_root_fetch(tmp_path):
    checkout = tmp_path / "checkout"
    shutil.copytree(ROOT / "scripts", checkout / "scripts")
    root = checkout / "workspace" / "CN2024000001A"
    root.mkdir(parents=True)
    state_path = root / "workflow_state.json"
    initial = load(checkout / "scripts/start_workflow_case.py", "proactive_v7_initializer")._initial_state("CN2024000001A")
    state_path.write_text(json.dumps(initial))
    key = "proactive_amended_claims"
    attempt = {"attempt_id": "attempt_001", "contract_version": 6, "status": "running", "attempt_dir": f"attempts/{key}/attempt_001", "output_file": f"attempts/{key}/attempt_001/result.json", "input_files": [], "artifact_files": []}
    task = {"agent": "fetch", "mode": key, "status": "running", "attempts": [attempt]}
    marker = {"task_key": key, "agent": "fetch", "attempt_id": "attempt_001", "status": "running", "attempt_dir": attempt["attempt_dir"], "output_file": attempt["output_file"], "input_files": [], "contract_version": 6}
    operations = [{"op": "add", "path": f"/tasks/{key}", "value": task}, {"op": "add", "path": "/running_tasks/-", "value": marker}]
    wrong = copy.deepcopy(operations)
    wrong[0]["path"] = "/tasks/target_patent"
    wrong[0]["value"]["mode"] = "target_patent"
    wrong[1]["value"]["task_key"] = "target_patent"
    before = state_path.read_bytes()
    cli(checkout, "scripts/update_workflow_state.py", ["--state", state_path, "--expected-revision", 0, "--ops-json", json.dumps(wrong)], valid=False)
    assert state_path.read_bytes() == before
    cli(checkout, "scripts/update_workflow_state.py", ["--state", state_path, "--expected-revision", 0, "--ops-json", json.dumps(operations)])
    after = json.loads(state_path.read_text())
    assert after["tasks"][key]["attempts"][0]["contract_version"] == 6
    assert after["contract_version"] == 7


def test_prior_selected_amended_claims_can_be_registered_as_unchanged_and_changed_bytes_reject():
    helper = repair.ReplyRepairAcceptanceTest()
    helper.setUp()
    try:
        current = helper.root / helper.fixture.case_document_files["amended_claims"]
        inputs = {role: (helper.root / path, "user_file") for role, path in helper.fixture.case_document_files.items() if role != "amended_claims"}
        declaration = helper.root / "unchanged.txt"
        declaration.write_text("本次未修改权利要求", encoding="utf-8")
        inputs.update(unchanged_declaration=(declaration, "user_file"), current_claims=(current, "case_verified"))
        with patch.object(repair.PREPARER, "WORKSPACE", helper.root.parent.resolve()):
            result = repair.PREPARER.prepare_inputs(helper.root, "CN2024000001A", 4, inputs, registered_current_claims_sha256=sha(current))
            manifest = json.loads((helper.root / result["manifest_file"]).read_text())
            origin = next(item for item in manifest["inputs"] if item["role"] == "current_claims")["verified_case_document"]
            assert origin["source_role"] == "amended_claims"
            assert origin["result_sha256"] == helper._round()["selected_case_documents"]["amended_claims"]["result_sha256"]
            before = helper.state_path.read_bytes()
            current.write_bytes(current.read_bytes() + b"\nchanged claims")
            try:
                repair.PREPARER.prepare_inputs(helper.root, "CN2024000001A", 4, inputs, dry_run=True, registered_current_claims_sha256=sha(current))
            except ValueError:
                pass
            else:
                raise AssertionError("modified prior selected claims were accepted")
            assert helper.state_path.read_bytes() == before
    finally:
        helper.tearDown()


def _prepare_awaiting_round(checkout, source_case, *, name="handoff-reply", application_number=None, changed_claims=False):
    fixture = repair.ROUND_FIXTURE.ReplyRoundValidationTest()
    fixture.setUp()
    info = json.loads((source_case / "task_info.json").read_text())
    try:
        fixture.claims = info["claims"]
        if changed_claims:
            fixture.claims = copy.deepcopy(fixture.claims)
            fixture.claims[0]["text"] += " with a different required limitation"
        identity = application_number or info["task_id"]
        source = fixture.root.parent / "handoff-source"
        source.mkdir()
        claims_text = "\n".join(f"{claim['claim_number']}. {claim['text']}" for claim in fixture.claims) + "\n"
        values = {"amended_claims": claims_text, "original_claims": claims_text,
                  "applicant_statement": "\n".join(f"Claim {c['claim_number']}: {c['text']}" for c in fixture.claims),
                  "previous_office_action": "D1: CN100001A\n", "original_description": "Original description\n", "original_publication": "Published text\n"}
        inputs = {}
        for role, value in values.items():
            path = source / (role + ".txt")
            path.write_text(value)
            inputs[role] = (path, "user_file")
        imported = repair.ROUND_FIXTURE.PREPARER.prepare_inputs(fixture.root, identity, 3, inputs)
        fixture.manifest_file, fixture.manifest_sha = imported["manifest_file"], imported["manifest_sha256"]
        manifest = json.loads((fixture.root / fixture.manifest_file).read_text())
        fixture.input_hashes = {item["role"]: item["copy_sha256"] for item in manifest["inputs"]}
        fixture.case_document_tasks, fixture.case_document_pointers, fixture.case_document_files = fixture.make_case_documents(manifest)
        for role, text in values.items():
            pointer = fixture.case_document_pointers[role]
            path = fixture.root / pointer["file_path"]
            path.write_text(text)
            result_path = fixture.root / pointer["result_file"]
            result = json.loads(result_path.read_text())
            result.update(task_id=identity, application_number=identity, char_count=len(text))
            result["identity_check"].update(expected_application_number=identity, observed_application_number=identity)
            result_path.write_text(json.dumps(result))
        state = {"contract_version": 5, "revision": 0, "tasks": fixture.case_document_tasks, "running_tasks": [], "reply_rounds": {fixture.round_id: {"notice_round": 3, "application_number": identity, "status": "input_ready", "input_manifest_file": fixture.manifest_file, "input_manifest_sha256": fixture.manifest_sha, "selected_case_documents": fixture.case_document_pointers}}}
        state.update(search_source_priority={"status": "pending"}, search_gap_exists=False, search_gap_source_files=[], gap_source_routes={}, search_loops={"novelty_search": {"status": "not_started"}}, paper_search_loops={"novelty_search": {"status": "not_started"}})
        for family in ("amendment_review_oa_03", "reply_review_precheck_oa_03", "reply_review_oa_03", "reply_oa_03"):
            shutil.rmtree(fixture.root / "attempts" / family, ignore_errors=True)
        for path in (fixture.root / "reply_rounds" / fixture.round_id).glob("*.md"):
            path.unlink()
        rebuild_selection_binding(fixture.root, state, repair.VALIDATOR.SECURITY)
        (fixture.root / "workflow_state.json").write_text(json.dumps(state))
        root = copied(checkout, fixture, name)
        dispatch = cli(checkout, "scripts/start_reply_stage_attempt.py", ["--state", root / "workflow_state.json", "--stage", "amendment-review", "--notice-round", 3, "--attempt-id", "attempt_001", "--expected-revision", 0])
        result = fixture.amendment()
        result.update(application_number=identity, statement_complete_claim_numbers=[c["claim_number"] for c in fixture.claims], gate={"status": "blocked_full_review"}, hypothesis={"status": "ambiguous", "affected_claim_numbers": [], "affected_claims": []})
        # The fixture anchor belongs to the same source bytes copied into this
        # temporary checkout; all candidate admission happens through the CLI.
        shutil.copy2(fixture.root / result["claim_anchor_file"], root / result["claim_anchor_file"])
        (root / dispatch["output_file"]).write_text(json.dumps(result))
        cli(checkout, "scripts/start_reply_stage_attempt.py", ["--state", root / "workflow_state.json", "--stage", "amendment-review", "--notice-round", 3, "--attempt-id", "attempt_001", "--expected-revision", 1, "--bind-claim-anchor"])
        cli(checkout, "scripts/update_workflow_state.py", ["--state", root / "workflow_state.json", "--expected-revision", 2, "--ops-json", json.dumps([{"op": "add", "path": "/tasks/amendment-review:oa_03/attempts/0/result_sha256", "value": sha(root / dispatch["output_file"])}])])
        cli(checkout, "scripts/validate_reply_candidate.py", ["--task", root, "--candidate-task-key", "amendment-review:oa_03", "--candidate-attempt-id", "attempt_001", "--apply", "--expected-revision", 3])
        return root
    finally:
        fixture.tearDown()


def test_checked_full_review_handoff_and_builder_guard_preserve_old_attempts_and_require_exact_source():
    def completed(case, *_unused):
        assert case.run_action("settle", {"full_completion": True})["status"] == "full_complete"
        root = _prepare_awaiting_round(case.checkout, case.case)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text())
        assert state["reply_rounds"]["oa_03_reply"]["status"] == "awaiting_full_review"
        before = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}
        cli(case.checkout, "scripts/build_reply_task_info.py", ["--workspace-root", root, "--round-id", "oa_03_reply", "--expected-revision", state["revision"]], valid=False)
        assert {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
        args = ["--workspace-root", root, "--round-id", "oa_03_reply", "--expected-revision", state["revision"], "--full-review-workspace", case.case]
        cli(case.checkout, "scripts/resume_reply_full_review.py", [*args, "--user-confirmation", " "], valid=False)
        assert state_path.read_bytes() == before["workflow_state.json"]
        for options in ({"name": "different-claims", "changed_claims": True}, {"name": "different-case", "application_number": "CN2024000001A"}):
            other = _prepare_awaiting_round(case.checkout, case.case, **options)
            original = {str(p.relative_to(other)): p.read_bytes() for p in other.rglob("*") if p.is_file()}
            rejected = cli(case.checkout, "scripts/resume_reply_full_review.py", ["--workspace-root", other, "--round-id", "oa_03_reply", "--expected-revision", json.loads((other / "workflow_state.json").read_text())["revision"], "--full-review-workspace", case.case, "--user-confirmation", "User explicitly confirmed this full review."], valid=False)
            assert "same authoritative Reply claims" in rejected.stdout or "different application" in rejected.stdout
            assert {str(p.relative_to(other)): p.read_bytes() for p in other.rglob("*") if p.is_file()} == original
        # A completed review of different claims is refused, even if the case
        # identifier happens to match.
        source_info = case.case / "task_info.json"
        saved_info = source_info.read_bytes()
        changed = json.loads(saved_info)
        changed["claims"][0]["text"] += " changed limitation"
        source_info.write_text(json.dumps(changed))
        cli(case.checkout, "scripts/resume_reply_full_review.py", [*args, "--user-confirmation", "User confirmed full review for these exact claims."], valid=False)
        assert state_path.read_bytes() == before["workflow_state.json"]
        source_info.write_bytes(saved_info)
        receipt = cli(case.checkout, "scripts/resume_reply_full_review.py", [*args, "--user-confirmation", "User confirmed full review for these exact claims."])
        assert receipt["status"] == "input_ready"
        record = receipt["full_review_handoff"]
        assert {"feature", "judge", "report"}.issubset({item["kind"] for item in record["inputs"]})
        assert record["prior_task_selections"]["amendment-review:oa_03"]["result_sha256"]
        for path, data in before.items():
            if path.startswith("attempts/"):
                assert (root / path).read_bytes() == data
        dispatch = cli(case.checkout, "scripts/start_reply_stage_attempt.py", ["--state", state_path, "--stage", "amendment-review", "--notice-round", 3, "--attempt-id", "attempt_002", "--expected-revision", receipt["revision"]])
        assert {item["copy_path"] for item in record["inputs"]}.issubset(dispatch["input_files"])
        final = json.loads(state_path.read_text())
        old = final["tasks"]["amendment-review:oa_03"]["attempts"][0]
        assert old["status"] == "completed" and old["result_sha256"] == record["prior_task_selections"]["amendment-review:oa_03"]["result_sha256"]
    retrieval._run_v7_retrieval_scenario(after_novelty_completion=completed)
