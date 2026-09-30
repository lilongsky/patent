"""Recover an uninvoked Web specialist through the actual coordinator CLI."""

from __future__ import annotations

import copy
import hashlib
import json
from contextlib import contextmanager

import pytest

from tests import test_coordinator_v7_newcase_round_closure as C
from tests import test_coordinator_v7_recovery_completion as RC
from tests import test_coordinator_v7_review_round_closure as REVIEW
from tests import test_coordinator_v7_web as W


@contextmanager
def _web_case(*, runtime_id=None):
    with C._case() as (case, _raw):
        for source in ("patent", "paper"):
            dispatch = C._start(case, source)
            case.run_action("intervene", {
                "kind": "end_local_execution", "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
                "failure_code": "CONTROLLED_SOURCE_UNAVAILABLE", "provider_calls_not_started": True,
                "reason": "The preceding source ended before any provider call or official output.",
            })
            attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1]
            case.run_action("intervene", C._close_failure(dispatch, attempt, source))
        case.run_action("intervene", {
            "kind": "open_web_round", "source": "web", "search_goal": "novelty_search",
            "round_id": "web_round_001", "reason": "Use the remaining frozen source after both preceding sources failed.",
        })
        executor = {"mode": "specialist", "execution_id": "web-never-launched"}
        if runtime_id is not None:
            executor["runtime_task_id"] = runtime_id
        dispatch = case.run_action("start", {
            "agent": "search", "round_id": "web_round_001",
            "executor": executor,
        })["dispatch"]
        web = W.CoordinatorV7WebTest()
        web.case, web.checkout, web.state_path = case.case, case.checkout, case.state_path
        yield case, web, dispatch


def _end_prelaunch(case, dispatch):
    case.run_action("intervene", {
        "kind": "end_prelaunch_execution", "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
        "execution_id": "web-never-launched", "failure_code": "NATIVE_LAUNCH_REJECTED",
        "reason": "No native execution or provider request was created.",
        "runtime_not_started": True, "provider_calls_not_started": True,
    })


def _retry(case, *, success=True, execution_id="web-fresh-recovery", strategy=None):
    return case.run_action("start", {
        "agent": "search", "round_id": "web_round_001",
        "executor": {"mode": "coordinator", "execution_id": execution_id},
        "strategy": strategy or {},
    }, success=success)


def _finish_case(case):
    # Reuse only the two exact selected legacy Fetch inputs. Register Compare
    # obligations and run their actual v7 publication/acceptance before delivery.
    for doc_id in ("CN115034454A", "CN115659845A"):
        task_key = f"fetch_{doc_id}"
        state = case.read_state()
        record = state["tasks"][task_key]["attempts"][0]
        result_file = record["output_file"]
        result = json.loads((case.case / result_file).read_text())
        fulltext = state["documents"][doc_id]["selected_fulltext_file"]
        selected = {"task_key": task_key, "result_file": result_file, "fetch_result": result,
                    "fulltext_file": fulltext, "fulltext_sha256": hashlib.sha256((case.case / fulltext).read_bytes()).hexdigest()}
        registered = case.run_action("register-material", {
            "source": doc_id, "source_kind": "reference", "source_type": "user",
            "purposes": ["document_review"], "requested_actions": ["compare"], "required_by": "user_explicit_all",
        })
        candidate = registered["candidate_ids"][0]
        case.run_action("intervene", {
            "kind": "resolve_identity", "candidate_id": candidate,
            "reason": "Bind the exact selected legacy full-text receipt.",
            "verification": {"status": "verified", "resolved_identity": {"kind": "publication_number", "value": doc_id},
                             "publication_date_status": "verified", "publication_date": result["publication_date"],
                             "evidence_path": result_file, "evidence_sha256": hashlib.sha256((case.case / result_file).read_bytes()).hexdigest(),
                             "source": "selected legacy Fetch receipt", "observed_at": "2026-09-23T00:00:00Z"},
        })
        dispatch = case.start_compare_from_selected_fetch(doc_id, candidate, task_key)["dispatch"]
        case.publish_legacy_fetch_compare(doc_id, candidate, selected, dispatch)
    case.publish_selected_judge(execution_id="judge-after-web-recovery")
    case.complete_selected_report()
    standalone = RC._standalone(case)
    complete = case.run_action("settle", {"full_completion": True})
    return standalone, complete


def test_prelaunch_web_retries_same_business_round_and_accepts_closes_success():
    with _web_case() as (case, web, first):
        _end_prelaunch(case, first)
        ended = case.read_state()
        old = copy.deepcopy(ended["tasks"][first["task_key"]]["attempts"][-1])
        old_round = copy.deepcopy(ended["web_search_rounds"]["web_round_001"])
        old_loop = copy.deepcopy(ended["web_search_loops"]["novelty_search"])
        assert old_round["status"] == old_loop["status"] == "running"
        assert ended["running_tasks"] == []
        second = _retry(case)["dispatch"]
        assert (second["task_key"], second["attempt_id"]) == (first["task_key"], "attempt_002")
        state = case.read_state()
        assert state["tasks"][first["task_key"]]["attempts"][0] == old
        assert state["web_search_rounds"]["web_round_001"] == old_round
        assert state["web_search_loops"]["novelty_search"] == old_loop
        web._write_success(second["task_key"], second["attempt_id"], "novelty_search")
        case.run_action("accept", {"task_key": second["task_key"], "attempt_id": second["attempt_id"]})
        case.run_action("intervene", {"kind": "close_web_round", "round_id": "web_round_001",
                                      "reason": "The recovered Web attempt completed and its result was accepted."})
        closed = case.read_state()
        assert closed["tasks"][first["task_key"]]["attempts"][0] == old
        assert closed["tasks"][first["task_key"]]["selected_attempt"] == "attempt_002"
        assert closed["web_search_rounds"]["web_round_001"]["status"] == "completed"
        assert closed["web_search_loops"]["novelty_search"]["status"] == "completed"
        assert closed["running_tasks"] == []
        assert closed["provider_calls_used"] == 1
        standalone, complete = _finish_case(case)
        assert standalone["valid"] is True, standalone
        assert complete["status"] == "full_complete", complete
        assert case.read_state()["tasks"][first["task_key"]]["attempts"][0] == old


@pytest.mark.parametrize("conflict", ["unproved", "native", "raw", "changed_proof", "same_id", "live", "wrong_round", "frozen_input", "changed_plan", "retry_limit", "provider_budget"])
def test_web_same_round_retry_requires_exact_prelaunch_proof_and_fresh_execution(conflict):
    with _web_case(runtime_id="controlled-web-runtime" if conflict == "native" else None) as (case, _web, first):
        if conflict == "native":
            case.run_action("intervene", {"kind": "terminate_runtime", "task_key": first["task_key"],
                                         "attempt_id": first["attempt_id"], "runtime_task_id": "controlled-web-runtime",
                                         "runtime_generation": 1, "terminal_status": "interrupted",
                                         "reason": "Controlled native cancellation with no prelaunch proof."})
        elif conflict != "unproved":
            _end_prelaunch(case, first)
        state = case.read_state()
        attempt = state["tasks"][first["task_key"]]["attempts"][-1]
        if conflict == "raw":
            C._write_json(case.case / attempt["attempt_dir"] / "evidence/q1.json", {"provider": "minimax", "provider_status": "error"})
        elif conflict == "changed_proof":
            attempt["prelaunch_failure"]["failure_code"] = "FORGED_NO_LAUNCH"
            C._write_json(case.state_path, state)
        elif conflict == "live":
            state["running_tasks"].append(copy.deepcopy(attempt["recovery_marker"]))
            C._write_json(case.state_path, state)
        elif conflict == "wrong_round":
            state["tasks"][first["task_key"]]["web_search_round_id"] = "web_round_999"
            C._write_json(case.state_path, state)
        elif conflict == "frozen_input":
            path = case.case / attempt["input_files"][0]
            path.write_bytes(path.read_bytes() + b"\n")
        elif conflict == "retry_limit":
            case.run_action("intervene", {"kind": "adjust_default", "field": "retry_limit", "value": 1,
                                         "reason": "Apply an explicit single-attempt default."})
        elif conflict == "provider_budget":
            case.run_action("record-intent", {"scope": "new_review", "instruction": "No provider call is now authorized.",
                                              "hard_policy": {"provider_call_budget": 0}})
        before = REVIEW._snapshot(case)
        _retry(case, success=False, execution_id="web-never-launched" if conflict == "same_id" else "web-fresh-recovery",
               strategy={"query_plan": "different business plan"} if conflict == "changed_plan" else None)
        assert REVIEW._snapshot(case) == before


def _write_missing_credential_failure(case, dispatch):
    attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1]
    base = W.FAILURE_SNAPSHOT / "attempts/web_search_novelty_search/attempt_001"
    raw_bytes = (base / "evidence/q1.json").read_bytes()
    raw_relative = f"{attempt['attempt_dir']}/evidence/q1.json"
    raw_path = case.case / raw_relative
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_path.write_bytes(raw_bytes)
    case.run_action("intervene", {"kind": "record_web_artifacts", "task_key": dispatch["task_key"],
                                 "attempt_id": dispatch["attempt_id"], "reason": "Retain the exact controlled local missing-credential receipt.",
                                 "artifacts": [{"path": raw_relative, "sha256": hashlib.sha256(raw_bytes).hexdigest()}]})
    result = json.loads((base / "result.json").read_text())
    result["attempt_id"] = dispatch["attempt_id"]
    result["queries"][0]["receipt_file"] = raw_relative
    C._write_json(case.case / attempt["attempt_dir"] / "result.preflight.json", result)
    case.run_action("intervene", {"kind": "end_local_execution", "task_key": dispatch["task_key"],
                                 "attempt_id": dispatch["attempt_id"], "terminal_status": "failed", "failure_code": "service_failure",
                                 "reason": "The recovered Web business execution has a validated local service failure."})
    case.run_action("intervene", {"kind": "close_web_round", "round_id": "web_round_001",
                                  "reason": "Close the recovered Web source using its actual typed failure receipt."})
    return raw_relative, raw_bytes


def test_prelaunch_web_then_typed_failure_requires_new_plan_and_reaches_final_gate():
    with _web_case() as (case, web, first):
        _end_prelaunch(case, first)
        old = copy.deepcopy(case.read_state()["tasks"][first["task_key"]]["attempts"][0])
        second = _retry(case)["dispatch"]
        raw_path, raw_bytes = _write_missing_credential_failure(case, second)
        state = case.read_state()
        assert state["tasks"][first["task_key"]]["attempts"][0] == old
        assert state["web_search_rounds"]["web_round_001"]["status"] == "failed"
        assert state["provider_calls_used"] == 0 and state["running_tasks"] == []
        failed = copy.deepcopy(state["tasks"][first["task_key"]]["attempts"][1])
        failed_round = copy.deepcopy(state["web_search_rounds"]["web_round_001"])
        standalone, complete = _finish_case(case)
        # A real service failure keeps Web eligible under its existing policy.
        # It cannot reuse the same business round or claim completed coverage.
        assert standalone["valid"] is False, standalone
        assert any(item["code"] == "BASE_VALIDATOR" and "eligible novelty WebSearch" in item["message"]
                   for item in standalone["errors"]), standalone
        assert complete["status"] == "phase_result" and complete["full_completion_ready"] is False
        before = REVIEW._snapshot(case)
        _retry(case, success=False, execution_id="invalid-same-round-business-retry")
        case.run_action("intervene", {
            "kind": "open_web_round", "source": "web", "search_goal": "novelty_search",
            "round_id": "web_round_002", "reason": "Attempt to repeat the formally failed plan.",
        }, success=False)
        assert REVIEW._snapshot(case) == before

        strategy = {"query_direction": "feature relationship technical article"}
        case.run_action("intervene", {
            "kind": "open_web_round", "source": "web", "search_goal": "novelty_search",
            "round_id": "web_round_002", "strategy": strategy,
            "reason": "Recover the actual service failure through a distinct recorded business plan.",
        })
        third = case.run_action("start", {
            "agent": "search", "round_id": "web_round_002", "strategy": strategy,
            "executor": {"mode": "coordinator", "execution_id": "web-business-provider-retry"},
        })["dispatch"]
        assert (third["task_key"], third["attempt_id"]) == (first["task_key"], "attempt_003")
        web._write_success(third["task_key"], third["attempt_id"], "novelty_search", round_id="web_round_002")
        case.run_action("accept", {"task_key": third["task_key"], "attempt_id": third["attempt_id"]})
        case.run_action("intervene", {
            "kind": "close_web_round", "round_id": "web_round_002",
            "reason": "The changed business plan completed with an accepted Web candidate lead.",
        })
        case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": "report",
            "reason": "Deliver fresh evidence after the changed Web business plan completed.",
        })
        RC._new_judge_report(case, "fresh-judge-after-web-provider-retry")
        standalone = RC._standalone(case)
        complete = case.run_action("settle", {"full_completion": True})
        assert standalone["valid"] is True, standalone
        assert complete["status"] == "full_complete", complete
        final = case.read_state()
        assert final["tasks"][first["task_key"]]["attempts"][:2] == [old, failed]
        assert final["tasks"][first["task_key"]]["selected_attempt"] == "attempt_003"
        assert final["web_search_rounds"]["web_round_001"] == failed_round
        assert final["web_search_rounds"]["web_round_002"]["status"] == "completed"
        assert final["running_tasks"] == [] and final["provider_calls_used"] == 1
        assert (case.case / raw_path).read_bytes() == raw_bytes
