"""A final Reply checkpoint resumes through the real CLI without rewriting history."""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
from unittest.mock import patch

from tests import test_runtime_audit_reply_routes as routes
from tests import test_reply_repair_acceptance as repair
from tests.reply_test_helpers import rebuild_selection_binding, claim_features


def _state(root):
    return json.loads((root / "workflow_state.json").read_text())


def _cli(checkout, root, leaf, args, *, valid=True):
    script_root = routes.ROOT if leaf == "validate_workflow_contract.py" else checkout
    result = subprocess.run([sys.executable, str(script_root / "scripts" / leaf), *map(str, args)],
                            text=True, capture_output=True, timeout=15)
    assert (result.returncode == 0) is valid, result.stdout + result.stderr
    if not valid:
        return result
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return result.stdout


def _start(checkout, root, stage, attempt_id):
    return _cli(checkout, root, "start_reply_stage_attempt.py", [
        "--state", root / "workflow_state.json", "--expected-revision", _state(root)["revision"],
        "--stage", stage, "--notice-round", 3, "--attempt-id", attempt_id,
    ])


def _apply(checkout, root, dispatch, result, *, valid=True):
    path = root / dispatch["output_file"]
    # Controlled agent outputs and their hashes are fixtures; no native runtime
    # identity is invented. Admission and authoritative selection use the CLI.
    path.write_text(json.dumps(result))
    state = _state(root)
    task = state["tasks"][dispatch["task_key"]]
    attempt = next(item for item in task["attempts"] if item["attempt_id"] == dispatch["attempt_id"])
    attempt["result_sha256"] = routes.sha(path)
    (root / "workflow_state.json").write_text(json.dumps(state))
    before = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()} if not valid else None
    response = _cli(checkout, root, "validate_reply_candidate.py", [
        "--task", root, "--candidate-task-key", dispatch["task_key"],
        "--candidate-attempt-id", dispatch["attempt_id"], "--apply",
        "--expected-revision", _state(root)["revision"],
    ], valid=valid)
    if before is not None:
        assert {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    return response


def _build(checkout, root, *, valid=True):
    return _cli(checkout, root, "build_reply_task_info.py", [
        "--workspace-root", root, "--notice-round", 3,
        "--expected-revision", _state(root)["revision"],
    ], valid=valid)


def _modern_selected_fetches(checkout, helper, identity):
    """Actual Fetch registrations, followed by controlled completed fixtures."""
    root = helper.root
    state = _state(root)
    for doc_id in ("CN112527848A", "CN112699134A"):
        state["tasks"].pop(f"fetch_{doc_id}_oa_03")
        state["documents"].pop(doc_id)
    (root / "workflow_state.json").write_text(json.dumps(state))
    for doc_id in ("CN112527848A", "CN112699134A"):
        dispatch = _cli(checkout, root, "start_fetch_attempt.py", [
            "--state", root / "workflow_state.json", "--expected-revision", _state(root)["revision"],
            "--mode", "comparative_docs", "--input-origin", "user_publication_id", "--doc-id", doc_id,
            "--reply-round-id", "oa_03_reply", "--attempt-id", "attempt_001",
        ])
        fulltext = root / dispatch["fulltext_output_file"]
        text = doc_id + "\n" + "\n".join(claim["text"] for claim in helper.fixture.claims) + "\n"
        fulltext.write_text(text)
        result = {"task_key": dispatch["task_key"], "attempt_id": "attempt_001", "task_id": identity,
                  "mode": "comparative_docs", "status": "success", "method": "google_patents_html",
                  "file_path": dispatch["fulltext_output_file"], "char_count": len(text), "error_code": None, "error": None,
                  "input_origin": "user_publication_id", "batch_id": None, "doc_id": doc_id,
                  "source_round_id": dispatch["source_round_id"], "search_goal": dispatch["search_goal"], "d_result_file": None,
                  "publication_date": "20200101", "filing_date": "20190101", "priority_dates": ["20190101"],
                  "has_formula": False, "formula_count": 0,
                  "attempts": [{"source": "google_patents", "status": "success", "identity_match": True,
                                "complete": True, "source_url": f"https://patents.google.com/patent/{doc_id}/en"}]}
        path = root / dispatch["output_file"]
        path.write_text(json.dumps(result))
        validation = subprocess.run([
            sys.executable, str(checkout / ".agents/skills/fetch-document/scripts/validate_fetch_result.py"),
            "--workspace-root", str(root), "--result-file", str(path), "--mode", "comparative_docs",
            "--input-origin", "user_publication_id", "--task-key", dispatch["task_key"], "--attempt-id", "attempt_001",
            "--fulltext-output-file", dispatch["fulltext_output_file"],
        ], text=True, capture_output=True, timeout=15)
        assert validation.returncode == 0, validation.stdout + validation.stderr
        state = _state(root)
        task = state["tasks"][dispatch["task_key"]]
        task.update(status="completed", selected_attempt="attempt_001")
        task["attempts"][0].update(status="completed", result_sha256=routes.sha(path))
        state["running_tasks"] = [item for item in state["running_tasks"] if item["task_key"] != dispatch["task_key"]]
        state["documents"][doc_id] = {"selected_f_attempt": "attempt_001", "f_status": "completed", "f_attempts": [{
            "attempt_id": "attempt_001", "fulltext_file": dispatch["fulltext_output_file"], "result_file": dispatch["output_file"]}]}
        rebuild_selection_binding(root, state, repair.VALIDATOR.SECURITY)
        (root / "workflow_state.json").write_text(json.dumps(state))


def _exercise_final_handoff(*, same_workspace=False, after_completion=None):
    def completed(case, *_unused):
        helper = repair.ReplyRepairAcceptanceTest()
        helper.setUp()
        old_workspace = repair.STARTER.WORKSPACE
        try:
            fixture = helper.fixture
            info = json.loads((case.case / "task_info.json").read_text())
            identity, fixture.claims = info["task_id"], info["claims"]
            source = fixture.root.parent / "resume-case-sources"
            source.mkdir()
            claims_text = "\n".join(f"{claim['claim_number']}. {claim['text']}" for claim in fixture.claims) + "\n"
            values = {"amended_claims": claims_text, "original_claims": claims_text,
                      "applicant_statement": "\n".join(f"Claim {c['claim_number']}: {c['text']}" for c in fixture.claims),
                      "previous_office_action": "D1: CN112527848A\nD2: CN112699134A\n",
                      "original_description": "Original description\n", "original_publication": "Published text\n"}
            inputs = {}
            for role, contents in values.items():
                path = source / (role + ".txt")
                path.write_text(contents)
                inputs[role] = (path, "user_file")
            with patch.object(repair.ROUND_FIXTURE.PREPARER, "WORKSPACE", fixture.root.parent.resolve()):
                imported = repair.ROUND_FIXTURE.PREPARER.prepare_inputs(fixture.root, identity, 3, inputs)
            fixture.manifest_file, fixture.manifest_sha = imported["manifest_file"], imported["manifest_sha256"]
            manifest = json.loads((fixture.root / fixture.manifest_file).read_text())
            helper.fixture.input_hashes = {item["role"]: item["copy_sha256"] for item in manifest["inputs"]}
            fixture.case_document_tasks, fixture.case_document_pointers, fixture.case_document_files = fixture.make_case_documents(manifest)
            for role, contents in values.items():
                pointer = fixture.case_document_pointers[role]
                artifact = fixture.root / pointer["file_path"]
                artifact.write_text(contents)
                result_path = fixture.root / pointer["result_file"]
                result = json.loads(result_path.read_text())
                result.update(task_id=identity, application_number=identity, char_count=len(contents))
                result["identity_check"].update(expected_application_number=identity, observed_application_number=identity)
                result_path.write_text(json.dumps(result))
            state = _state(fixture.root)
            state.update(revision=0, tasks=fixture.case_document_tasks, running_tasks=[], reply_rounds={fixture.round_id: {
                "notice_round": 3, "application_number": identity, "status": "input_ready",
                "input_manifest_file": fixture.manifest_file, "input_manifest_sha256": fixture.manifest_sha,
                "selected_case_documents": fixture.case_document_pointers}})
            rebuild_selection_binding(fixture.root, state, repair.VALIDATOR.SECURITY)
            (fixture.root / "workflow_state.json").write_text(json.dumps(state))
            (fixture.root / "task_info.json").unlink()
            root = case.checkout / "workspace" / "final-handoff-reply"
            shutil.copytree(fixture.root, root)
            helper.root, helper.state_path = root, root / "workflow_state.json"
            _cli(case.checkout, root, "register_reply_citations.py", [
                "--workspace-root", root, "--notice-round", 3, "--expected-revision", _state(root)["revision"],
            ])
            helper._add_selected_fetches()
            # These controlled selected Fetches belong to the same verified
            # application as the round, rather than the generic harness case.
            state = _state(root)
            for task in state["tasks"].values():
                if task.get("agent") == "fetch" and not task.get("reply_round_id"):
                    attempt = task["attempts"][0]
                    path = root / attempt["output_file"]
                    fetched = json.loads(path.read_text())
                    fetched["task_id"] = identity
                    path.write_text(json.dumps(fetched))
                    attempt["result_sha256"] = routes.sha(path)
            rebuild_selection_binding(root, state, repair.VALIDATOR.SECURITY)
            (root / "workflow_state.json").write_text(json.dumps(state))
            _modern_selected_fetches(case.checkout, helper, identity)
            repair.STARTER.WORKSPACE = root.parent.resolve()
            assert repair.WORKFLOW.validate_task_workspace(root) == []

            initial_amendment = _start(case.checkout, root, "amendment-review", "attempt_001")
            helper._amendment_candidate(initial_amendment["output_file"])
            amendment = json.loads((root / initial_amendment["output_file"]).read_text())
            amendment.update(application_number=identity,
                             statement_complete_claim_numbers=[claim["claim_number"] for claim in fixture.claims],
                             amendment_changes=[{"claim_number": claim["claim_number"], "kinds": ["replace"],
                                                 "summary": "material claim wording", "basis_locations": [f"original_claims: claim {claim['claim_number']}"]}
                                                for claim in fixture.claims])
            shutil.copy2(fixture.root / amendment["claim_anchor_file"], root / amendment["claim_anchor_file"])
            anchor = _cli(case.checkout, root, "start_reply_stage_attempt.py", [
                "--state", root / "workflow_state.json", "--expected-revision", _state(root)["revision"],
                "--stage", "amendment-review", "--notice-round", 3, "--attempt-id", "attempt_001", "--bind-claim-anchor",
            ])
            amendment.update(claim_anchor_file=anchor["claim_anchor_file"], claim_anchor_sha256=anchor["claim_anchor_sha256"])
            _apply(case.checkout, root, initial_amendment, amendment)

            precheck = _start(case.checkout, root, "reply-review-precheck", "attempt_001")
            helper._precheck_candidate(precheck["output_file"])
            prior_precheck = json.loads((root / precheck["output_file"]).read_text())
            prior_precheck["application_number"] = identity
            _apply(case.checkout, root, precheck, prior_precheck)
            old_info = _build(case.checkout, root)
            old_info_path = root / old_info["oa_task_info_file"]
            old_info_bytes = old_info_path.read_bytes()

            feature_id = "attempt_002" if same_workspace else "attempt_001"
            if same_workspace:
                prior_dir = "attempts/reply_feature_oa_03/attempt_001"
                prior_output = prior_dir + "/result.json"
                (root / prior_dir).mkdir(parents=True)
                old_feature = {"retrieval_contract_version": 2, "task_key": "reply-feature:oa_03", "attempt_id": "attempt_001",
                               "task_info_file": old_info["oa_task_info_file"], "task_info_sha256": old_info["oa_task_info_sha256"],
                               "claims_sha256": repair.VALIDATOR.sha256_json(fixture.claims), "atomic_features": claim_features(fixture.claims)}
                (root / prior_output).write_text(json.dumps(old_feature))
                state = _state(root)
                state["tasks"]["reply-feature:oa_03"] = {"agent": "feature", "reply_round_id": "oa_03_reply",
                    "status": "interrupted", "selected_attempt": None, "attempts": [{
                        "attempt_id": "attempt_001", "status": "interrupted", "attempt_dir": prior_dir, "output_file": prior_output,
                        "input_files": [old_info["oa_task_info_file"]], "artifact_files": [], "reply_semantic_contract_version": 1,
                        "result_sha256": routes.sha(root / prior_output)}]}
                (root / "workflow_state.json").write_text(json.dumps(state))
            feature = _start(case.checkout, root, "reply-feature", feature_id)
            with patch.object(helper, "_set_result_hash", lambda *_args: None):
                helper._feature_result(feature["output_file"])
            feature_result = json.loads((root / feature["output_file"]).read_text())
            feature_result["attempt_id"] = feature_id
            _apply(case.checkout, root, feature, feature_result)
            if same_workspace:
                state = _state(root)
                state["tasks"]["reply-feature:oa_03"]["attempts"][0]["status"] = "late_completed"
                (root / "workflow_state.json").write_text(json.dumps(state))
            compares = []
            for doc_id in ("CN112527848A", "CN112699134A"):
                dispatch = _cli(case.checkout, root, "start_reply_stage_attempt.py", [
                    "--state", root / "workflow_state.json", "--expected-revision", _state(root)["revision"],
                    "--stage", "reply-compare", "--notice-round", 3, "--attempt-id", "attempt_001", "--doc-id", doc_id,
                ])
                helper._compare_result(dispatch["output_file"], doc_id, feature["output_file"])
                _apply(case.checkout, root, dispatch, json.loads((root / dispatch["output_file"]).read_text()))
                compares.append(dispatch["output_file"])
            judge = _start(case.checkout, root, "reply-judge", "attempt_001")
            helper._judge_result(judge["output_file"], feature["output_file"], compares, precheck["output_file"])
            _apply(case.checkout, root, judge, json.loads((root / judge["output_file"]).read_text()))
            final = _start(case.checkout, root, "reply-review", "attempt_001")
            helper._review_candidate(final["output_file"])
            review = json.loads((root / final["output_file"]).read_text())
            review.update(application_number=identity, outcome="unassessable", full_review_handoff=True)
            review["reply_plan"][0].update(disposition="unassessable", assessment={
                "kind": repair.VALIDATOR.ASSESSMENT_KINDS["unassessable"], "text": "A confirmed full review is required."})
            _apply(case.checkout, root, final, review)
            assert _state(root)["reply_rounds"]["oa_03_reply"]["status"] == "awaiting_full_review"
            assert repair.WORKFLOW.validate_task_workspace(root) == []
            root_info_bytes = None
            if same_workspace:
                side_state, merged = _state(root), _state(case.case)
                for relative in ("attempts", "reply_rounds", ".reply-snapshots", "reply_inputs"):
                    if (root / relative).exists():
                        shutil.copytree(root / relative, case.case / relative, dirs_exist_ok=True)
                side_tasks = {key: task for key, task in side_state["tasks"].items()
                              if key != "fetch_CN999999999A"}
                for task in side_tasks.values():
                    task["reply_round_id"] = "oa_03_reply"
                    for attempt in task["attempts"]:
                        attempt["contract_version"] = 6
                merged["tasks"].update(side_tasks)
                merged.setdefault("reply_rounds", {}).update(side_state["reply_rounds"])
                context = routes.load(case.checkout / "scripts/reply_fetch_context.py", "same_case_reply_fetch_context")
                for key, task in side_tasks.items():
                    if key.startswith("fetch_"):
                        attempt = task["attempts"][0]
                        fetched = json.loads((case.case / attempt["output_file"]).read_text())
                        task.update(mode="comparative_docs", doc_id=fetched["doc_id"], doc_type="patent")
                        attempt.update(reply_round_id="oa_03_reply",
                                       reply_fetch_context=context.derive(case.case, merged, "oa_03_reply", fetched["doc_id"]))
                # The root v7 candidate-document graph stays intact; selected
                # OA Fetches are separate c6 tasks addressed by the OA table.
                rebuild_selection_binding(case.case, merged, repair.VALIDATOR.SECURITY)
                (case.case / "workflow_state.json").write_text(json.dumps(merged))
                root = case.case
                helper.root, helper.state_path = root, root / "workflow_state.json"
                repair.STARTER.WORKSPACE = root.parent.resolve()
                old_info_path = root / old_info["oa_task_info_file"]
                root_info_bytes = (root / "task_info.json").read_bytes()
                assert repair.WORKFLOW.validate_task_workspace(root) == []
            old_attempts = {str(path.relative_to(root)): path.read_bytes()
                            for path in (root / "attempts").rglob("*") if path.is_file()}
            # Use the precise modern Fetch registry after the root graph and
            # side graph merge, never legacy document-table indexing.
            def selected_fulltext(doc_id):
                errors = []
                values = repair.VALIDATOR.selected_fetch_fulltexts(root, _state(root), errors)
                assert errors == [], errors
                return values[doc_id]["file"]
            helper._selected_fulltext = selected_fulltext

            _cli(case.checkout, root, "resume_reply_full_review.py", [
                "--workspace-root", root, "--round-id", "oa_03_reply", "--expected-revision", _state(root)["revision"],
                "--full-review-workspace", case.case, "--user-confirmation", "Use this completed review for the same claims.",
            ])
            handoff_record = _state(root)["reply_rounds"]["oa_03_reply"]["full_review_handoff"]
            frozen_files = {item["copy_path"]: (root / item["copy_path"]).read_bytes() for item in handoff_record["inputs"]}
            for key in ("checkpoint_snapshot_file", "source_state_snapshot_file"):
                frozen_files[handoff_record[key]] = (root / handoff_record[key]).read_bytes()
            frozen = root / _state(root)["reply_rounds"]["oa_03_reply"]["full_review_handoff"]["inputs"][0]["copy_path"]
            original = frozen.read_bytes()
            frozen.write_bytes(original + b"changed")
            before = (root / "workflow_state.json").read_bytes()
            _cli(case.checkout, root, "start_reply_stage_attempt.py", [
                "--state", root / "workflow_state.json", "--expected-revision", _state(root)["revision"],
                "--stage", "amendment-review", "--notice-round", 3, "--attempt-id", "attempt_002",
            ], valid=False)
            assert (root / "workflow_state.json").read_bytes() == before
            frozen.write_bytes(original)

            amended = _start(case.checkout, root, "amendment-review", "attempt_002")
            amendment = copy.deepcopy(amendment)
            amendment["attempt_id"] = "attempt_002"
            shutil.copy2(root / amendment["claim_anchor_file"], root / amended["attempt_dir"] / "claim_anchors.json")
            anchor = _cli(case.checkout, root, "start_reply_stage_attempt.py", [
                "--state", root / "workflow_state.json", "--expected-revision", _state(root)["revision"],
                "--stage", "amendment-review", "--notice-round", 3, "--attempt-id", "attempt_002", "--bind-claim-anchor",
            ])
            amendment.update(claim_anchor_file=anchor["claim_anchor_file"], claim_anchor_sha256=anchor["claim_anchor_sha256"])
            _apply(case.checkout, root, amended, amendment)
            new_precheck = _start(case.checkout, root, "reply-review-precheck", "attempt_002")
            prior_precheck.update(attempt_id="attempt_002", amendment_review_file=amended["output_file"],
                                 amendment_review_sha256=routes.sha(root / amended["output_file"]))
            _apply(case.checkout, root, new_precheck, prior_precheck)
            if same_workspace:
                late_output = root / "attempts/reply_feature_oa_03/attempt_001/result.json"
                prior_contents = late_output.read_bytes()
                late_output.write_bytes(prior_contents + b"changed")
                before = (root / "workflow_state.json").read_bytes()
                _build(case.checkout, root, valid=False)
                assert (root / "workflow_state.json").read_bytes() == before
                assert old_info_path.read_bytes() == old_info_bytes
                late_output.write_bytes(prior_contents)
            new_info = _build(case.checkout, root)
            assert new_info["oa_task_info_file"] == f"reply_rounds/oa_03_reply/full_review_task_info/{new_info['oa_task_info_sha256']}.json"
            assert new_info["oa_task_info_file"] != old_info["oa_task_info_file"]
            assert old_info_path.read_bytes() == old_info_bytes
            if root_info_bytes is not None:
                assert (root / "task_info.json").read_bytes() == root_info_bytes
            for relative, contents in old_attempts.items():
                assert (root / relative).read_bytes() == contents
            assert repair.WORKFLOW.validate_task_workspace(root) == []
            next_feature = _start(case.checkout, root, "reply-feature", "attempt_003" if same_workspace else "attempt_002")
            assert new_info["oa_task_info_file"] in next_feature["input_files"]
            if same_workspace:
                attempts = _state(root)["tasks"]["reply-feature:oa_03"]["attempts"]
                assert [(item["attempt_id"], item["status"]) for item in attempts] == [
                    ("attempt_001", "late_completed"), ("attempt_002", "completed"), ("attempt_003", "running")]
            assert repair.WORKFLOW.validate_task_workspace(root) == []
            with patch.object(helper, "_set_result_hash", lambda *_args: None):
                helper._feature_result(next_feature["output_file"])
            feature_result = json.loads((root / next_feature["output_file"]).read_text())
            feature_result["attempt_id"] = next_feature["attempt_id"]
            _apply(case.checkout, root, next_feature, feature_result)
            new_compares = []
            for doc_id in ("CN112527848A", "CN112699134A"):
                dispatch = _cli(case.checkout, root, "start_reply_stage_attempt.py", [
                    "--state", root / "workflow_state.json", "--expected-revision", _state(root)["revision"],
                    "--stage", "reply-compare", "--notice-round", 3, "--attempt-id", "attempt_002", "--doc-id", doc_id,
                ])
                with patch.object(helper, "_set_result_hash", lambda *_args: None):
                    helper._compare_result(dispatch["output_file"], doc_id, next_feature["output_file"])
                value = json.loads((root / dispatch["output_file"]).read_text())
                value["attempt_id"] = "attempt_002"
                if not new_compares:
                    old_judge_path = root / handoff_record["prior_task_selections"]["reply-judge:oa_03"]["output_file"]
                    old_judge_bytes = old_judge_path.read_bytes()
                    old_judge_path.write_bytes(old_judge_bytes + b"changed")
                    rejected = _apply(case.checkout, root, dispatch, value, valid=False)
                    assert "frozen prior" in rejected.stdout, rejected.stdout
                    old_judge_path.write_bytes(old_judge_bytes)
                _apply(case.checkout, root, dispatch, value)
                new_compares.append(dispatch["output_file"])
            new_judge = _start(case.checkout, root, "reply-judge", "attempt_002")
            with patch.object(helper, "_set_result_hash", lambda *_args: None):
                helper._judge_result(new_judge["output_file"], next_feature["output_file"], new_compares, new_precheck["output_file"])
            judge_result = json.loads((root / new_judge["output_file"]).read_text())
            judge_result["attempt_id"] = "attempt_002"
            _apply(case.checkout, root, new_judge, judge_result)
            new_final = _start(case.checkout, root, "reply-review", "attempt_002")
            with patch.object(helper, "_set_result_hash", lambda *_args: None):
                helper._review_candidate(new_final["output_file"])
            final_result = json.loads((root / new_final["output_file"]).read_text())
            final_result.update(application_number=identity, attempt_id="attempt_002")
            final_result["reply_plan"][0]["evidence_files"] = new_compares
            _apply(case.checkout, root, new_final, final_result)
            reply = _start(case.checkout, root, "reply", "attempt_001")
            body = fixture.markdown("negative")
            for field in ("output_file", "delivery_file"):
                (root / reply[field]).write_text(body)
            state = _state(root)
            state["tasks"][reply["task_key"]]["attempts"][0]["result_sha256"] = routes.sha(root / reply["output_file"])
            (root / "workflow_state.json").write_text(json.dumps(state))
            _cli(case.checkout, root, "validate_reply_candidate.py", [
                "--task", root, "--candidate-task-key", reply["task_key"], "--candidate-attempt-id", "attempt_001",
                "--apply", "--expected-revision", state["revision"],
            ])
            assert _state(root)["reply_rounds"]["oa_03_reply"]["status"] == "completed"
            assert repair.WORKFLOW.validate_task_workspace(root) == []
            _cli(case.checkout, root, "validate_workflow_contract.py", ["--task", root])
            assert old_info_path.read_bytes() == old_info_bytes
            for relative, contents in old_attempts.items():
                assert (root / relative).read_bytes() == contents
            for relative, contents in frozen_files.items():
                assert (root / relative).read_bytes() == contents
            if after_completion is not None:
                after_completion(root, {"same_workspace": same_workspace, "old_task_info_file": str(old_info_path.relative_to(root)),
                    "old_task_info_sha256": routes.sha(old_info_path),
                    "current_task_info_file": _state(root)["reply_rounds"]["oa_03_reply"]["oa_task_info_file"],
                    "old_attempt_hashes": {relative: routes.sha(root / relative) for relative in old_attempts},
                    "frozen_input_hashes": {relative: routes.sha(root / relative) for relative in frozen_files},
                    "round_status": _state(root)["reply_rounds"]["oa_03_reply"]["status"]})
        finally:
            repair.STARTER.WORKSPACE = old_workspace
            helper.tearDown()

    routes.retrieval._run_v7_retrieval_scenario(after_novelty_completion=completed)


def test_final_unassessable_handoff_rebuilds_task_info_and_preserves_old_attempts():
    _exercise_final_handoff()


def test_same_workspace_full_review_handoff_and_resume_preserve_root_and_reply_history():
    _exercise_final_handoff(same_workspace=True)
