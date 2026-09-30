"""Exercise empty and failed new-review source closure through the real v7 CLI."""

from __future__ import annotations

import hashlib
import json
import subprocess
import copy
from contextlib import contextmanager

import pytest

from tests import test_coordinator_v7_retrieval as RETRIEVAL


@contextmanager
def _case():
    case = RETRIEVAL.ACCEPTANCE.CoordinatorV7AcceptanceTest()
    case.setUp()
    raw = RETRIEVAL.RAW.SearchV2AssemblyTests()
    raw.setUp()
    try:
        case.install_legacy_selected_review_basis()
        yield case, raw
    finally:
        raw.tearDown()
        case.tearDown()


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _cli(*args):
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def _start(case, source="patent", *, specialist=False, runtime_id=None):
    round_id = "round_empty" if source == "patent" else "paper_empty"
    case.run_action("intervene", {
        "kind": "open_round", "source": source, "search_goal": "novelty_search",
        "round_id": round_id, "reason": "Controlled new-review source boundary.",
    })
    executor = {"mode": "specialist" if specialist else "coordinator"}
    if runtime_id is not None:
        executor["runtime_task_id"] = runtime_id
    return case.run_action("start", {
        "agent": "search" if source == "patent" else "paper", "round_id": round_id,
        "executor": executor,
    })["dispatch"]


def _local_diagnostic(case, attempt):
    relative = f"{attempt['attempt_dir']}/evidence/local_validation.json"
    path = case.case / relative
    _write_json(path, {"status": "local_invalid", "upstream_called": False, "provider_calls_used": 0,
                      "error_code": "CONTROLLED_INVALID_ARGUMENTS", "error": "No provider request was made."})
    return {"path": relative, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _assemble_ordinary(case, raw_fixture, dispatch, *, candidates=False, provider_failure=False, local_diagnostic=False):
    attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1]
    plan = raw_fixture._plan()
    plan.update(task_id=RETRIEVAL.ACCEPTANCE.PUBLICATION, round_id="round_empty")
    queries = plan["search_queries"]["epo"]
    queries[0]["term_groups"][0]["terms"] = ["acquiring"]
    queries[0]["cql"] = "acquiring"
    queries[1]["term_groups"][0]["terms"] = ["load"]
    queries[1]["term_groups"][1]["terms"] = ["statistics"]
    queries[1]["cql"] = "load AND statistics"
    queries[2]["term_groups"][0]["terms"] = ["load"]
    queries[2]["term_groups"][1]["terms"] = ["carbon"]
    queries[2]["cql"] = "load AND carbon"
    semantic = case.case / attempt["semantic_handoff_file"]
    _write_json(semantic, plan)
    receipts = []
    for index, (query, raw_spec) in enumerate(zip(queries, raw_fixture.raw_specs)):
        query_id = raw_spec[0]
        ids = ["CN100001A"] if candidates and index == 0 else []
        relative = f"{attempt['attempt_dir']}/evidence/{query_id}.json"
        path = case.case / relative
        raw = raw_fixture._raw(query_id, query["cql"], len(ids), ids, 1)
        raw["request"].update(cutoff=dispatch["prior_art_cutoff_date"], output_path=str(path))
        if provider_failure and index == 0:
            raw.update(status="error", error="Controlled provider transport failure", error_code="HTTP_ERROR")
        _write_json(path, raw)
        receipts.append({"path": relative, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    if local_diagnostic:
        receipts.append(_local_diagnostic(case, attempt))
    case.run_action("intervene", {
        "kind": "record_retrieval_artifacts", "task_key": dispatch["task_key"],
        "attempt_id": dispatch["attempt_id"], "artifacts": receipts,
        "reason": "Bind each controlled EPO response before assembly.",
    })
    draft = case.case / attempt["attempt_dir"] / "result.preflight.json"
    _cli("python3", str(case.checkout / "scripts/assemble_search_v2_result.py"),
         "--mode", "draft", "--task", str(case.case), "--task-key", dispatch["task_key"],
         "--attempt-id", dispatch["attempt_id"], "--plan", str(semantic), "--output", str(draft))
    return attempt, receipts, draft


def _close_failure(dispatch, attempt, source="patent"):
    receipt = {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]}
    if attempt.get("failure_signature") is not None:
        receipt["failure_signature"] = attempt["failure_signature"]
    else:
        receipt.update(runtime_task_id=attempt["runtime_task_id"], runtime_generation=attempt["runtime_generation"])
    return {
        "kind": "close_round" if source == "patent" else "close_paper_round",
        "round_id": "round_empty" if source == "patent" else "paper_empty",
        "source_status": "failed", "terminal_receipt": receipt,
        "reason": "Explicitly terminate this source after its exact execution ended.",
    }


def test_selected_zero_hit_search_closes_without_fake_screen_and_preserves_evidence():
    with _case() as (case, raw):
        dispatch = _start(case)
        request = {"kind": "close_round", "round_id": "round_empty", "disposition": "no_candidates",
                   "reason": "All provider windows genuinely returned zero hits."}
        running = case.read_state()
        case.run_action("intervene", request, success=False)
        assert case.read_state()["revision"] == running["revision"]
        attempt, receipts, _ = _assemble_ordinary(case, raw, dispatch)
        case.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]})
        accepted = case.read_state()
        saved_attempt = accepted["tasks"][dispatch["task_key"]]["attempts"][-1]
        snapshots = {item["path"]: (case.case / item["path"]).read_bytes() for item in receipts}
        raw_path = case.case / receipts[0]["path"]
        raw_path.write_bytes(b"{}\n")
        tampered = case.run_action("intervene", request, success=False)
        assert "changed bytes" in tampered["error"]
        raw_path.write_bytes(snapshots[receipts[0]["path"]])
        frozen = case.case / saved_attempt["selected_inputs"][0]["path"]
        frozen_bytes = frozen.read_bytes()
        frozen.write_bytes(frozen_bytes + b" \n")
        stale = case.run_action("intervene", request, success=False)
        assert "frozen" in stale["error"] or "hash" in stale["error"] or "changed" in stale["error"]
        frozen.write_bytes(frozen_bytes)
        assert case.read_state()["revision"] == accepted["revision"]
        closed = case.run_action("intervene", request)
        assert closed["disposition"] == "no_candidates"
        state = case.read_state()
        round_state = state["rounds"]["round_empty"]
        assert round_state["status"] == "completed"
        assert round_state.get("screen_task_keys") in (None, [])
        assert not any(task["agent"] == "screen" for task in state["tasks"].values())
        assert round_state["no_candidates_receipt"]["retrieval_artifacts"] == receipts
        assert state["search_loops"]["novelty_search"]["termination_reason"] == "no_relevant_candidates"
        assert state["search_loops"]["novelty_search"]["coverage_complete"] is False
        assert state["tasks"][dispatch["task_key"]]["attempts"][-1] == saved_attempt
        assert state["provider_calls_used"] == accepted["provider_calls_used"]
        assert round_state["completed_substantive_rounds"] == 0
        for path, data in snapshots.items():
            assert (case.case / path).read_bytes() == data
        case.run_action("intervene", request, success=False)
        assert case.read_state()["revision"] == state["revision"]


def test_nonempty_selected_search_cannot_use_no_candidates_closure():
    with _case() as (case, raw):
        dispatch = _start(case)
        _assemble_ordinary(case, raw, dispatch, candidates=True)
        case.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]})
        before = case.read_state()
        denied = case.run_action("intervene", {
            "kind": "close_round", "round_id": "round_empty", "disposition": "no_candidates",
            "reason": "A real candidate cannot be discarded as zero hits.",
        }, success=False)
        assert "zero-result" in denied["error"] or "zero hits" in denied["error"]
        assert case.read_state()["revision"] == before["revision"]
        planned = case.run_action("intervene", {
            "kind": "plan_screen_batches", "round_id": "round_empty", "reason": "Screen the actual raw candidate.",
        })
        assert planned["candidate_count"] == 1


def test_zero_hit_closure_preserves_non_provider_local_diagnostic_without_billing_it():
    with _case() as (case, raw):
        dispatch = _start(case)
        _, receipts, _ = _assemble_ordinary(case, raw, dispatch, local_diagnostic=True)
        diagnostic = receipts[-1]
        path = case.case / diagnostic["path"]
        original = path.read_bytes()
        case.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]})
        accepted = case.read_state()
        attempt = accepted["tasks"][dispatch["task_key"]]["attempts"][-1]
        assert attempt["provider_calls_accounted"] == 3
        request = {"kind": "close_round", "round_id": "round_empty", "disposition": "no_candidates",
                   "reason": "Three complete zero-hit provider windows also retain one zero-call diagnostic."}
        path.write_bytes(original + b"\n")
        case.run_action("intervene", request, success=False)
        assert case.read_state()["revision"] == accepted["revision"]
        path.write_bytes(original)
        case.run_action("intervene", request)
        state = case.read_state()
        assert state["rounds"]["round_empty"]["status"] == "completed"
        assert state["rounds"]["round_empty"]["no_candidates_receipt"]["retrieval_artifacts"] == receipts
        assert state["tasks"][dispatch["task_key"]]["attempts"][-1] == attempt
        assert state["provider_calls_used"] == accepted["provider_calls_used"]
        assert state["rounds"]["round_empty"]["provider_calls_used"] == 3
        assert state["rounds"]["round_empty"]["completed_substantive_rounds"] == 0
        assert path.read_bytes() == original


def test_provider_failure_with_no_candidates_does_not_become_zero_hit_completion():
    with _case() as (case, raw):
        dispatch = _start(case)
        _, _, draft = _assemble_ordinary(case, raw, dispatch, provider_failure=True)
        assert json.loads(draft.read_text())["status"] == "failed"
        case.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]}, success=False)
        before = case.read_state()
        case.run_action("intervene", {
            "kind": "close_round", "round_id": "round_empty", "disposition": "no_candidates",
            "reason": "A provider error is not a zero-hit response.",
        }, success=False)
        assert case.read_state()["revision"] == before["revision"]


@pytest.mark.parametrize("source", ["patent", "paper"])
@pytest.mark.parametrize("terminal_status", ["failed", "interrupted"])
def test_local_failed_or_cancelled_source_round_closes_with_exact_receipt(source, terminal_status):
    with _case() as (case, _raw):
        dispatch = _start(case, source)
        bucket = "rounds" if source == "patent" else "paper_rounds"
        case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
            "terminal_status": terminal_status, "failure_code": "CONTROLLED_SOURCE_EXECUTION_ENDED",
            "provider_calls_not_started": True, "reason": "Controlled execution ended before any provider call.",
        })
        ended = case.read_state()
        attempt = ended["tasks"][dispatch["task_key"]]["attempts"][-1]
        request = _close_failure(dispatch, attempt, source)
        forged = {**request, "terminal_receipt": {**request["terminal_receipt"], "failure_signature": "0" * 64}}
        case.run_action("intervene", forged, success=False)
        output = case.case / attempt["output_file"]
        output.write_bytes(b'{"status":"completed"}\n')
        hidden = case.run_action("intervene", request, success=False)
        assert "official" in hidden["error"]
        output.unlink()
        assert case.read_state()["revision"] == ended["revision"]
        closed = case.run_action("intervene", request)
        assert closed["source_status"] == "failed"
        state = case.read_state()
        assert state[bucket][request["round_id"]]["status"] == "failed"
        loop_bucket = "search_loops" if source == "patent" else "paper_search_loops"
        expected_reason = "cancelled_source_terminal" if terminal_status == "interrupted" else "failed_source_terminal"
        assert state[loop_bucket]["novelty_search"]["termination_reason"] == expected_reason
        assert state["tasks"][dispatch["task_key"]]["attempts"][-1] == attempt
        assert state["provider_calls_used"] == ended["provider_calls_used"]
        # The next source remains executable after the failed round is formally closed.
        next_source = "paper" if source == "patent" else "patent"
        next_round = "fallback_paper" if next_source == "paper" else "fallback_patent"
        case.run_action("intervene", {"kind": "open_round", "source": next_source, "search_goal": "novelty_search",
                                     "round_id": next_round, "reason": "Continue through the actual fallback source."})
        fallback = case.run_action("start", {"agent": "paper" if next_source == "paper" else "search",
                                            "round_id": next_round, "executor": {"mode": "coordinator"}})
        assert fallback["status"] == "started"


@pytest.mark.parametrize("source", ["patent", "paper"])
def test_closed_source_round_cannot_restart_with_changed_strategy_or_create_files(source):
    with _case() as (case, _raw):
        dispatch = _start(case, source)
        case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
            "failure_code": "CONTROLLED_SOURCE_STOP", "provider_calls_not_started": True,
            "reason": "The exact source execution ended before a provider call.",
        })
        attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1]
        request = _close_failure(dispatch, attempt, source)
        case.run_action("intervene", request)
        before_state = case.state_path.read_bytes()
        before_files = {str(path.relative_to(case.case)): path.read_bytes()
                        for path in case.case.rglob("*") if path.is_file()}
        before_directories = {str(path.relative_to(case.case)) for path in case.case.rglob("*") if path.is_dir()}
        denied = case.run_action("start", {
            "agent": "search" if source == "patent" else "paper", "round_id": request["round_id"],
            "strategy": {"retry_plan": "changed_after_source_closed"}, "executor": {"mode": "coordinator"},
        }, success=False)
        assert "register a new round" in denied["error"]
        assert case.state_path.read_bytes() == before_state
        assert {str(path.relative_to(case.case)): path.read_bytes()
                for path in case.case.rglob("*") if path.is_file()} == before_files
        assert {str(path.relative_to(case.case)) for path in case.case.rglob("*") if path.is_dir()} == before_directories
        assert len(case.read_state()["tasks"][dispatch["task_key"]]["attempts"]) == 1


@pytest.mark.parametrize("source", ["patent", "paper"])
def test_open_source_round_retains_changed_plan_retry(source):
    with _case() as (case, _raw):
        dispatch = _start(case, source)
        case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
            "failure_code": "CONTROLLED_SOURCE_REPLAN", "provider_calls_not_started": True,
            "reason": "The source task ended while the source round remains open for a changed plan.",
        })
        ended = case.read_state()
        old_attempt = ended["tasks"][dispatch["task_key"]]["attempts"][-1]
        round_id = "round_empty" if source == "patent" else "paper_empty"
        restarted = case.run_action("start", {
            "agent": "search" if source == "patent" else "paper", "round_id": round_id,
            "strategy": {"retry_plan": "new_open_round_strategy"}, "executor": {"mode": "coordinator"},
        })["dispatch"]
        assert restarted["attempt_id"] == "attempt_002"
        state = case.read_state()
        bucket = "rounds" if source == "patent" else "paper_rounds"
        assert state[bucket][round_id]["status"] == "registered"
        assert state["tasks"][dispatch["task_key"]]["status"] == "running"
        assert state["tasks"][dispatch["task_key"]]["attempts"][0] == old_attempt
        assert state["attempts_used"] == ended["attempts_used"] + 1
        assert state["provider_calls_used"] == ended["provider_calls_used"]


@pytest.mark.parametrize("source", ["patent", "paper"])
@pytest.mark.parametrize("terminal_status", ["failed", "interrupted"])
def test_native_failure_or_cancel_keeps_unknown_provider_reservation(source, terminal_status):
    with _case() as (case, _raw):
        used = case.read_state().get("provider_calls_used", 0)
        case.run_action("record-intent", {"scope": "new_review", "instruction": "Authorize one controlled provider allowance.",
                                          "hard_policy": {"provider_call_budget": used + 1}})
        dispatch = _start(case, source, specialist=True, runtime_id="controlled-newcase-source-native")
        running = case.read_state()
        attempt = running["tasks"][dispatch["task_key"]]["attempts"][-1]
        case.run_action("intervene", {
            "kind": "terminate_runtime", "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
            "runtime_task_id": attempt["runtime_task_id"], "runtime_generation": attempt["runtime_generation"],
            "terminal_status": terminal_status, "failure_code": "CONTROLLED_NATIVE_SOURCE_ENDED",
            "reason": "Controlled exact native runtime has ended without an official result.",
        })
        ended = case.read_state()
        attempt = ended["tasks"][dispatch["task_key"]]["attempts"][-1]
        assert attempt["provider_calls_unresolved"] == 1
        request = _close_failure(dispatch, attempt, source)
        case.run_action("intervene", request)
        state = case.read_state()
        assert state["tasks"][dispatch["task_key"]]["attempts"][-1] == attempt
        assert state["provider_calls_used"] == used
        budget = case.run_action("inspect")["provider_budget"]
        assert budget["unresolved_reservations"] == 1
        assert budget["remaining"] == 0


@pytest.mark.parametrize("source", ["patent", "paper"])
def test_validated_prelaunch_failure_can_explicitly_close_its_source(source):
    with _case() as (case, _raw):
        dispatch = _start(case, source, specialist=True)
        attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1]
        case.run_action("intervene", {
            "kind": "end_prelaunch_execution", "task_key": dispatch["task_key"],
            "attempt_id": dispatch["attempt_id"], "execution_id": attempt["executor"]["execution_id"],
            "failure_code": "CONTROLLED_NATIVE_LAUNCH_REJECTED", "runtime_not_started": True,
            "provider_calls_not_started": True, "reason": "Controlled launcher created no native execution.",
        })
        ended = case.read_state()
        attempt = ended["tasks"][dispatch["task_key"]]["attempts"][-1]
        assert attempt["status"] == "interrupted"
        request = _close_failure(dispatch, attempt, source)
        case.run_action("intervene", request)
        state = case.read_state()
        bucket = "rounds" if source == "patent" else "paper_rounds"
        assert state[bucket][request["round_id"]]["status"] == "failed"
        assert state["tasks"][dispatch["task_key"]]["attempts"][-1] == attempt
        assert state["provider_calls_used"] == ended["provider_calls_used"]


def test_unsupported_paper_goal_is_rejected_before_state_write():
    with _case() as (case, _raw):
        before = case.state_path.read_bytes()
        denied = case.run_action("intervene", {
            "kind": "open_round", "source": "paper", "search_goal": "common_knowledge_evidence",
            "round_id": "paper_unsupported", "reason": "This Paper goal has no supported downstream contract.",
        }, success=False)
        assert "not supported" in denied["error"]
        assert case.state_path.read_bytes() == before


def _v4_errors(case, dispatch, state):
    task = state["tasks"][dispatch["task_key"]]
    attempt = next(item for item in task["attempts"] if item["attempt_id"] == dispatch["attempt_id"])
    output = case.case / attempt["output_file"]
    errors = []
    RETRIEVAL.RAW.FIXTURES.VALIDATOR.validate_search_v4_attempt(
        case.case, case.case / attempt["attempt_dir"], output, dispatch["task_key"],
        dispatch["attempt_id"], task, attempt, state, json.loads(output.read_text()), errors,
    )
    return RETRIEVAL.RAW.FIXTURES.VALIDATOR._hard_validation_errors(errors)


def _close_gap_zero(case, dispatch, raw_fixture, *, route_id="route_001", round_id="round_002", local_diagnostic=False):
    attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1]
    targets = list(dispatch["target_features"])
    feature = json.loads((case.case / "attempts/feature/attempt_001/result.json").read_text())
    item = next(value for value in feature["atomic_features"] if value["id"] == targets[0])
    queries = []
    receipts = []
    for track, purpose, field in (("machine", "machine_translation_proximity", "translation_variants_en"),
                                   ("native", "native_expression_proximity", "synonyms_en")):
        term = item[field][0]
        cql = f'ta="{term}"'
        queries.append({"purpose": purpose, "basis_feature_ids": [targets[0]],
                        "term_groups": [{"terms": [term], "source": f"{targets[0]}.{field}"}],
                        "mandatory_terms_not_in_feature": [], "cql": cql})
        relative = f"{attempt['attempt_dir']}/evidence/zero_{track}.json"
        path = case.case / relative
        raw = raw_fixture._raw(f"zero_{track}", cql, 0, [], 1)
        raw["request"].update(cutoff=dispatch["prior_art_cutoff_date"], output_path=str(path))
        _write_json(path, raw)
        receipts.append({"path": relative, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    if local_diagnostic:
        receipts.append(_local_diagnostic(case, attempt))
    semantic = case.case / attempt["semantic_handoff_file"]
    _write_json(semantic, {"gap_route_id": route_id, "target_feature_ids": case.read_state()["gap_source_routes"][route_id]["target_feature_ids"],
                          "retrieval_target_feature_ids": [targets[0]], "search_queries": {"epo": queries}})
    case.run_action("intervene", {"kind": "record_retrieval_artifacts", "task_key": dispatch["task_key"],
                                 "attempt_id": dispatch["attempt_id"], "artifacts": receipts,
                                 "reason": "Register genuine controlled zero-result gap queries."})
    draft = case.case / attempt["attempt_dir"] / "result.preflight.json"
    _cli("python3", str(case.checkout / "scripts/assemble_search_v4_draft.py"), "--task", str(case.case),
         "--attempt-dir", str(case.case / attempt["attempt_dir"]), "--feature", dispatch["feature_result_file"],
         "--semantic", str(semantic), "--task-key", dispatch["task_key"], "--attempt-id", dispatch["attempt_id"],
         "--output", str(draft))
    case.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]})
    before = case.read_state()
    closed = case.run_action("intervene", {"kind": "close_round", "round_id": round_id,
                                          "disposition": "no_candidates", "reason": "Continue after verified empty gap windows."})
    state = case.read_state()
    assert _v4_errors(case, dispatch, state) == []
    forged = copy.deepcopy(state)
    forged["rounds"][round_id]["no_candidates_receipt"]["result_sha256"] = "0" * 64
    assert any("no_candidates" in error for error in _v4_errors(case, dispatch, forged))
    missing_decision = copy.deepcopy(state)
    missing_decision["coordination"]["decisions"] = [
        item for item in missing_decision["coordination"]["decisions"]
        if not (item.get("kind") == "close_round" and item.get("round_id") == round_id)
    ]
    assert any("no_candidates" in error for error in _v4_errors(case, dispatch, missing_decision))
    path = case.case / receipts[0]["path"]
    original = path.read_bytes()
    path.write_bytes(original + b"\n")
    assert any("raw receipt changed bytes" in error for error in _v4_errors(case, dispatch, state))
    path.write_bytes(original)
    if local_diagnostic:
        diagnostic_path = case.case / receipts[-1]["path"]
        original_diagnostic = diagnostic_path.read_bytes()
        diagnostic_path.write_bytes(original_diagnostic + b"\n")
        assert any("raw receipt changed bytes" in error for error in _v4_errors(case, dispatch, state))
        diagnostic_path.write_bytes(original_diagnostic)
    assert _v4_errors(case, dispatch, state) == []
    return before, closed, state


@pytest.mark.parametrize("local_diagnostic", [False, True])
def test_gap_zero_hits_advance_frozen_source_order_without_claiming_feature_coverage(local_diagnostic):
    def check(case, dispatch, _origin, raw_fixture):
        before, closed, state = _close_gap_zero(case, dispatch, raw_fixture, local_diagnostic=local_diagnostic)
        assert closed["next_source"] == "paper"
        state = case.read_state()
        route = state["gap_source_routes"]["route_001"]
        assert route["remaining_feature_ids"] == ["F3"]
        assert route["coverage_witnesses"] == before["gap_source_routes"]["route_001"]["coverage_witnesses"]
        assert route["source_progress"]["patent"] == "completed"
        assert route["source_progress"]["paper"] == "running"
        assert state["coverage_gap_exists"] is True and state["search_work_pending"] is True
        assert state["provider_calls_used"] == before["provider_calls_used"]
        errors = []
        RETRIEVAL.RAW.FIXTURES.VALIDATOR.validate_gap_source_routes(
            case.state_path, state, state["search_gap_source_files"], False, errors)
        assert RETRIEVAL.RAW.FIXTURES.VALIDATOR._hard_validation_errors(errors) == [], errors
        case.run_action("intervene", {"kind": "open_round", "source": "paper", "search_goal": "gap_search",
                                     "round_id": "paper_after_zero", "gap_route_id": "route_001",
                                     "reason": "Use the frozen fallback after zero patent hits."})
        paper = case.run_action("start", {"agent": "paper", "round_id": "paper_after_zero", "executor": {"mode": "coordinator"}})["dispatch"]
        assert paper["target_features"] == ["F3"]
        case.run_action("intervene", {"kind": "end_local_execution", "task_key": paper["task_key"],
                                     "attempt_id": paper["attempt_id"], "failure_code": "CONTROLLED_PAPER_STOP",
                                     "provider_calls_not_started": True,
                                     "reason": "Paper execution ended before a result or provider call."})
        ended = case.read_state()
        failed = ended["tasks"][paper["task_key"]]["attempts"][-1]
        next_closed = case.run_action("intervene", {
            "kind": "close_paper_round", "round_id": "paper_after_zero", "source_status": "failed",
            "terminal_receipt": {"task_key": paper["task_key"], "attempt_id": paper["attempt_id"],
                                 "failure_signature": failed["failure_signature"]},
            "reason": "Formally close the exact failed Paper fallback.",
        })
        assert next_closed["next_source"] == "web"
        assert case.read_state()["tasks"][paper["task_key"]]["attempts"][-1] == failed

    RETRIEVAL._run_v7_retrieval_scenario(check)


def test_mixed_route_zero_hits_preserve_whole_targets_and_only_route_residual_to_fallback():
    from tests import test_coordinator_v7_gap_revalidation as REVALIDATION

    def check(case, raw, _revised, search):
        before, closed, state = _close_gap_zero(
            case, search, raw, route_id="route_002", round_id="round_003",
        )
        assert closed["next_source"] == "paper"
        route = state["gap_source_routes"]["route_002"]
        assert route["target_feature_ids"] == ["F2", "F3"]
        assert route["remaining_feature_ids"] == ["F3"]
        assert route["source_evidence"][0]["resolved_feature_ids"] == ["F2"]
        assert route["coverage_witnesses"] == before["gap_source_routes"]["route_002"]["coverage_witnesses"] == []
        assert state["rounds"]["round_003"]["target_features"] == ["F3"]
        assert state["rounds"]["round_003"]["retrieval_target_feature_ids"] == ["F3"]
        assert state["gap_source_routes"]["route_001"] == before["gap_source_routes"]["route_001"]
        case.run_action("intervene", {"kind": "open_round", "source": "paper", "search_goal": "gap_search",
                                     "round_id": "paper_mixed_zero", "gap_route_id": "route_002",
                                     "reason": "Retrieve only the replacement route's unresolved F3."})
        paper = case.run_action("start", {"agent": "paper", "round_id": "paper_mixed_zero",
                                          "executor": {"mode": "coordinator"}})["dispatch"]
        assert paper["target_features"] == ["F3"]
        errors = []
        RETRIEVAL.RAW.FIXTURES.VALIDATOR.validate_gap_source_routes(
            case.state_path, case.read_state(), state["search_gap_source_files"], False, errors)
        assert RETRIEVAL.RAW.FIXTURES.VALIDATOR._hard_validation_errors(errors) == [], errors

    REVALIDATION._run_mixed_revalidation(check)
