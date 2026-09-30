"""Public recovery and final delivery with immutable interrupted history."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys

import pytest

from tests import test_coordinator_v7_retrieval as RETRIEVAL
from tests import test_coordinator_v7_paper_failure as PAPER_FAILURE


def _standalone(case):
    result = subprocess.run([
        sys.executable, str(case.checkout / "scripts/verify_case_completion.py"),
        "--task", str(case.case), "--json",
    ], capture_output=True, text=True, check=False)
    assert result.returncode in {0, 1}, result.stdout + result.stderr
    receipt = json.loads(result.stdout)
    assert (result.returncode == 0) is receipt["valid"]
    return receipt


def _new_judge_report(case, execution_id):
    case.run_action("intervene", {
        "kind": "reopen_selection", "task_key": "judge",
        "reason": "Re-evaluate the selected case evidence after recovery.",
    })
    case.publish_selected_judge(execution_id=execution_id)
    case.complete_selected_report()


def _write_state(case, state):
    case.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _require_blocked(case, *, task_active=True):
    before = case.state_path.read_bytes()
    receipt = _standalone(case)
    assert receipt["valid"] is False, receipt
    if task_active:
        assert any(item["code"] == "TASK_ACTIVE" for item in receipt["errors"]), receipt["errors"]
    assert case.state_path.read_bytes() == before
    settled = case.run_action("settle", {"full_completion": True})
    assert settled["status"] == "phase_result" and settled["full_completion_ready"] is False
    assert case.state_path.read_bytes() == before
    return receipt


def _formal_paper_failure(case, round_id, dispatch):
    helpers = case.checkout / "mcp_servers_mac"
    helpers.mkdir(exist_ok=True)
    shutil.copy2(PAPER_FAILURE.ROOT / "mcp_servers_mac/mcp_workspace.py", helpers / "mcp_workspace.py")
    fixture = PAPER_FAILURE.CoordinatorV7PaperFailureTest()
    fixture.case, fixture.round_id, fixture.dispatch = case, round_id, dispatch
    fixture.task_key, fixture.attempt_id = dispatch["task_key"], dispatch["attempt_id"]
    fixture.attempt = case.read_state()["tasks"][fixture.task_key]["attempts"][-1]
    fixture.attempt_dir = fixture.attempt["attempt_dir"]
    return fixture, fixture.prepare_failure()


def test_prelaunch_report_successor_and_fresh_judge_report_reach_full_completion():
    def check(case, _compared, _compare_attempt, _raw):
        case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": "report",
            "reason": "Prepare a fresh Report after the completed baseline.",
        })
        dispatch = case.run_action("start", {
            "agent": "report", "executor": {"mode": "specialist", "execution_id": "report-never-launched"},
        })["dispatch"]
        draft = case.case / dispatch["draft_file"]
        draft.write_bytes(b"# Mutable pre-launch draft prepared by coordinator\n")
        case.run_action("intervene", {
            "kind": "end_prelaunch_execution", "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
            "execution_id": "report-never-launched", "failure_code": "NATIVE_LAUNCH_REJECTED",
            "reason": "The native request did not create an execution or make a provider call.",
            "runtime_not_started": True, "provider_calls_not_started": True,
        })
        interrupted = case.read_state()
        old = copy.deepcopy(interrupted["tasks"]["report"]["attempts"][-1])
        old_bytes = draft.read_bytes()
        _require_blocked(case)
        _new_judge_report(case, "fresh-judge-after-report-prelaunch")
        complete = case.run_action("settle", {"full_completion": True})
        assert complete["status"] == "full_complete", complete
        state = case.read_state()
        assert state["tasks"]["report"]["selected_attempt"] == "attempt_003"
        assert state["tasks"]["report"]["attempts"][1] == old
        assert state["tasks"]["judge"]["selected_attempt"] == "attempt_002"
        assert state["running_tasks"] == [] and draft.read_bytes() == old_bytes
        assert _standalone(case)["valid"] is True
        saved_state = copy.deepcopy(state)

        for tamper in ("missing_proof", "proof_signature", "native_binding", "wrong_marker"):
            changed = copy.deepcopy(saved_state)
            history = changed["tasks"]["report"]["attempts"][1]
            if tamper == "missing_proof":
                del history["prelaunch_failure"]
            elif tamper == "proof_signature":
                history["prelaunch_failure"]["failure_code"] = "FORGED_NO_LAUNCH"
            elif tamper == "native_binding":
                history.update(runtime_task_id="unexpected-runtime", runtime_generation=1)
            elif tamper == "wrong_marker":
                history["recovery_marker"]["executor"]["execution_id"] = "another-execution"
            _write_state(case, changed)
            _require_blocked(case)
            _write_state(case, saved_state)
        for relative in ("unregistered-raw.json", "report.preflight.md"):
            target = draft.parent / relative
            original = target.read_bytes() if target.exists() else None
            target.write_bytes(b"changed immutable recovery basis\n")
            _require_blocked(case)
            if original is None:
                target.unlink()
            else:
                target.write_bytes(original)
        old_input = case.case / old["input_files"][-1]
        input_bytes = old_input.read_bytes()
        old_input.write_bytes(input_bytes + b" \n")
        _require_blocked(case)
        old_input.write_bytes(input_bytes)
        assert _standalone(case)["valid"] is True
        assert case.read_state()["tasks"]["report"]["attempts"][1] == old
        assert draft.read_bytes() == old_bytes

    RETRIEVAL._run_v7_retrieval_scenario(after_novelty_completion=check)


@pytest.mark.parametrize("execution_mode", ("coordinator", "specialist"))
def test_prelaunch_then_formal_paper_service_failure_and_fresh_delivery_reach_full_completion(execution_mode):
    def check(case, _compared, _compare_attempt, _raw):
        case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": "report",
            "reason": "Deliver a fresh report after the controlled Paper capability failure.",
        })
        used = case.read_state()["provider_calls_used"]
        case.run_action("record-intent", {
            "scope": "new_review", "instruction": "Authorize a controlled finite provider allowance.",
            "hard_policy": {"provider_call_budget": used + 20},
        })
        unknown = None
        if execution_mode == "coordinator":
            unknown_round = "paper_unknown_before_formal"
            case.run_action("intervene", {
                "kind": "open_round", "source": "paper", "search_goal": "novelty_search",
                "round_id": unknown_round, "reason": "Controlled prior Paper execution whose unused authorization remains unknown.",
            })
            prior = case.run_action("start", {
                "agent": "paper", "round_id": unknown_round,
                "executor": {"mode": "coordinator", "execution_id": "prior-paper-no-output"},
            })["dispatch"]
            case.run_action("intervene", {
                "kind": "end_local_execution", "task_key": prior["task_key"], "attempt_id": prior["attempt_id"],
                "terminal_status": "failed", "failure_code": "UNVERIFIED_PAPER_EXECUTION",
                "reason": "Execution ended without an official result; preserve the unresolved allowance.",
            })
            unknown = copy.deepcopy(case.read_state()["tasks"][prior["task_key"]]["attempts"][-1])
            assert unknown["provider_calls_unresolved"] == 20
            case.run_action("intervene", {
                "kind": "close_paper_round", "round_id": unknown_round, "source_status": "failed",
                "terminal_receipt": {"task_key": prior["task_key"], "attempt_id": prior["attempt_id"],
                                     "failure_signature": unknown["failure_signature"]},
                "reason": "Close the prior source while retaining its unresolved authorization.",
            })
            case.run_action("record-intent", {
                "scope": "new_review", "instruction": "Authorize a separate allowance while preserving the prior unknown balance.",
                "hard_policy": {"provider_call_budget": used + 40},
            })
        round_id = "paper_formal_after_prelaunch"
        case.run_action("intervene", {
            "kind": "open_round", "source": "paper", "search_goal": "novelty_search",
            "round_id": round_id, "reason": "Controlled optional Paper check after primary coverage.",
        })
        first = case.run_action("start", {
            "agent": "paper", "round_id": round_id,
            "executor": {"mode": "specialist", "execution_id": "formal-paper-never-launched"},
        })["dispatch"]
        case.run_action("intervene", {
            "kind": "end_prelaunch_execution", "task_key": first["task_key"], "attempt_id": first["attempt_id"],
            "execution_id": "formal-paper-never-launched", "failure_code": "NATIVE_LAUNCH_REJECTED",
            "reason": "No native execution or provider request was created.",
            "runtime_not_started": True, "provider_calls_not_started": True,
        })
        _require_blocked(case)
        old = copy.deepcopy(case.read_state()["tasks"][first["task_key"]]["attempts"][-1])
        executor = {"mode": execution_mode, "execution_id": "formal-paper-capability-check-" + execution_mode}
        if execution_mode == "specialist":
            # Exact fixture binding for the public terminal gate, never an
            # actual native invocation or a claim about a live runtime.
            executor["runtime_task_id"] = "controlled-formal-paper-runtime"
        second = case.run_action("start", {
            "agent": "paper", "round_id": round_id,
            "strategy": {"query_plan": "check the local Paper service capability"}, "executor": executor,
        })["dispatch"]
        assert second["role_io"]["provider_calls_remaining"] == 20
        fixture, (_result, files) = _formal_paper_failure(case, round_id, second)
        _require_blocked(case)
        if execution_mode == "coordinator":
            fixture.end()
        else:
            case.run_action("intervene", {
                "kind": "terminate_runtime", "task_key": second["task_key"], "attempt_id": second["attempt_id"],
                "runtime_task_id": executor["runtime_task_id"], "runtime_generation": 1,
                "terminal_status": "failed", "failure_code": "failed_mcp_unavailable",
                "reason": "Preserve the exact validated Paper service failure after verified execution exit.",
            })
        _new_judge_report(case, "judge-after-formal-paper-" + execution_mode)
        complete = case.run_action("settle", {"full_completion": True})
        assert complete["status"] == "full_complete", complete
        state = case.read_state()
        task = state["tasks"][second["task_key"]]
        terminal = copy.deepcopy(task["attempts"][-1])
        assert task["attempts"][0] == old and task["selected_attempt"] is None
        assert terminal["status"] == "failed" and terminal["provider_calls_accounted"] == 0
        assert terminal["provider_calls_remaining"] == 20 and terminal.get("provider_calls_unresolved", 0) == 0
        if unknown is not None:
            assert state["tasks"][prior["task_key"]]["attempts"][-1] == unknown
        assert state["paper_rounds"][round_id]["status"] == "failed" and state["running_tasks"] == []
        assert state["paper_search_loops"]["novelty_search"]["coverage_complete"] is False
        assert not any(item.get("kind") == "close_paper_round" and item.get("round_id") == round_id
                       for item in state["coordination"]["decisions"])
        assert _standalone(case)["valid"] is True
        saved = copy.deepcopy(state)
        for tamper in ("prelaunch_proof", "terminal_signature", "ending_identity", "accounting", "unresolved", "frozen_input", "closure_effect"):
            changed = copy.deepcopy(saved)
            attempts = changed["tasks"][second["task_key"]]["attempts"]
            if tamper == "prelaunch_proof":
                attempts[0]["prelaunch_failure"]["runtime_not_started"] = False
            elif tamper == "terminal_signature":
                attempts[-1]["failure_signature"] = "0" * 64
            elif tamper == "ending_identity":
                attempts[-1]["execution_ended"]["evidence"] = "unchecked termination"
            elif tamper == "accounting":
                attempts[-1]["provider_calls_accounted"] = 1
            elif tamper == "unresolved":
                attempts[-1]["provider_calls_unresolved"] = 20
            elif tamper == "frozen_input":
                attempts[-1]["selected_inputs"][-1]["sha256"] = "0" * 64
            else:
                changed["paper_search_loops"]["novelty_search"]["coverage_complete"] = True
            _write_state(case, changed)
            _require_blocked(case)
            _write_state(case, saved)
        for relative, data in files.items():
            target = case.case / relative
            target.write_bytes(data + b" \n")
            _require_blocked(case)
            target.write_bytes(data)
        unregistered = case.case / old["attempt_dir"] / "unregistered-provider-raw.json"
        unregistered.write_text('{"provider":"aminer"}\n', encoding="utf-8")
        _require_blocked(case)
        unregistered.unlink()
        assert _standalone(case)["valid"] is True
        assert case.read_state()["tasks"][second["task_key"]]["attempts"] == [old, terminal]
        assert all((case.case / relative).read_bytes() == data for relative, data in files.items())
        if unknown is not None:
            newer_round = "paper_typed_after_formal_recovery"
            case.run_action("intervene", {
                "kind": "open_round", "source": "paper", "search_goal": "novelty_search", "round_id": newer_round,
                "reason": "A later independent Paper round replaces the loop pointer after the recovered source closed.",
            })
            newer = case.run_action("start", {
                "agent": "paper", "round_id": newer_round,
                "executor": {"mode": "coordinator", "execution_id": "later-independent-paper-failure"},
            })["dispatch"]
            newer_fixture, (_newer_result, newer_files) = _formal_paper_failure(case, newer_round, newer)
            newer_fixture.end()
            case.run_action("intervene", {
                "kind": "reopen_selection", "task_key": "report",
                "reason": "Deliver a refreshed report for the later independently closed source round.",
            })
            _new_judge_report(case, "judge-after-later-paper-failure")
            assert case.run_action("settle", {"full_completion": True})["status"] == "full_complete"
            final = case.read_state()
            assert final["paper_search_loops"]["novelty_search"]["round_id"] == newer_round
            assert final["tasks"][second["task_key"]]["attempts"] == [old, terminal]
            assert final["tasks"][prior["task_key"]]["attempts"][-1] == unknown
            assert _standalone(case)["valid"] is True
            assert all((case.case / relative).read_bytes() == data for relative, data in {**files, **newer_files}.items())

    RETRIEVAL._run_v7_retrieval_scenario(after_novelty_completion=check)


@pytest.mark.parametrize("source", ("patent", "paper"))
@pytest.mark.parametrize("mode", ("prelaunch", "prelaunch_then_failed", "local", "native"))
def test_checked_interrupted_source_closure_and_fresh_delivery_reach_full_completion(source, mode):
    def check(case, _compared, _compare_attempt, _raw):
        case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": "report",
            "reason": "Deliver an updated report after a checked source interruption.",
        })
        round_id = "round_cancelled" if source == "patent" else "paper_cancelled"
        case.run_action("intervene", {
            "kind": "open_round", "source": source, "search_goal": "novelty_search",
            "round_id": round_id, "reason": "Controlled optional source attempt after completed primary coverage.",
        })
        executor = {"mode": "coordinator" if mode == "local" else "specialist", "execution_id": "source-interruption-" + mode}
        if mode == "native":
            # A controlled fixture binding, never a native invocation or a claim
            # about a production runtime. The public terminal gate uses it as
            # an exact identity exactly as existing runtime regression tests do.
            executor["runtime_task_id"] = "controlled-source-runtime-" + source
        dispatch = case.run_action("start", {
            "agent": "search" if source == "patent" else "paper", "round_id": round_id,
            "executor": executor,
        })["dispatch"]
        terminal = {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
                    "reason": "Controlled cancellation with preserved execution evidence."}
        if mode in {"prelaunch", "prelaunch_then_failed"}:
            case.run_action("intervene", {
                **terminal, "kind": "end_prelaunch_execution", "execution_id": executor["execution_id"],
                "failure_code": "NATIVE_LAUNCH_REJECTED", "runtime_not_started": True, "provider_calls_not_started": True,
            })
        elif mode == "local":
            case.run_action("intervene", {
                **terminal, "kind": "end_local_execution", "terminal_status": "interrupted",
                "failure_code": "LOCAL_SOURCE_CANCELLED", "provider_calls_not_started": True,
            })
        else:
            case.run_action("intervene", {
                **terminal, "kind": "terminate_runtime", "terminal_status": "interrupted",
                "runtime_task_id": executor["runtime_task_id"], "runtime_generation": 1,
            })
        ended = case.read_state()
        attempt = copy.deepcopy(ended["tasks"][dispatch["task_key"]]["attempts"][-1])
        _require_blocked(case)
        old_prelaunch = None
        if mode == "prelaunch_then_failed":
            old_prelaunch = copy.deepcopy(attempt)
            dispatch = case.run_action("start", {
                "agent": "search" if source == "patent" else "paper", "round_id": round_id,
                "strategy": {"acquisition_source": "different-after-prelaunch"},
                "executor": {"mode": "coordinator", "execution_id": "second-source-execution"},
            })["dispatch"]
            assert dispatch["attempt_id"] == "attempt_002"
            case.run_action("intervene", {
                "kind": "end_local_execution", "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
                "terminal_status": "failed", "failure_code": "SOURCE_PLAN_UNAVAILABLE",
                "provider_calls_not_started": True, "reason": "The changed acquisition plan could not start its provider request.",
            })
            attempt = copy.deepcopy(case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1])
            _require_blocked(case)
        receipt = {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]}
        if mode == "native":
            receipt.update(runtime_task_id=executor["runtime_task_id"], runtime_generation=1)
        else:
            receipt["failure_signature"] = attempt["failure_signature"]
        case.run_action("intervene", {
            "kind": "close_round" if source == "patent" else "close_paper_round",
            "round_id": round_id, "source_status": "failed", "terminal_receipt": receipt,
            "reason": "Explicitly resolve this interrupted source without claiming zero hits or coverage.",
        })
        _new_judge_report(case, "fresh-judge-after-" + source + "-" + mode)
        complete = case.run_action("settle", {"full_completion": True})
        assert complete["status"] == "full_complete", complete
        state = case.read_state()
        assert state["tasks"][dispatch["task_key"]]["attempts"][-1] == attempt
        assert state["tasks"][dispatch["task_key"]]["status"] == ("failed" if old_prelaunch is not None else "interrupted")
        if old_prelaunch is not None:
            assert state["tasks"][dispatch["task_key"]]["attempts"][0] == old_prelaunch
        assert state["running_tasks"] == []
        assert _standalone(case)["valid"] is True
        if source == "patent" and mode == "prelaunch":
            saved = copy.deepcopy(state)
            decision = next(item for item in saved["coordination"]["decisions"] if item.get("kind") == "close_round" and item.get("round_id") == round_id)
            changed = copy.deepcopy(saved)
            changed["coordination"]["decisions"].remove(decision)
            _write_state(case, changed)
            _require_blocked(case)
            _write_state(case, saved)
            changed = copy.deepcopy(saved)
            altered = next(item for item in changed["coordination"]["decisions"] if item.get("kind") == "close_round" and item.get("round_id") == round_id)
            altered["terminal_receipt"]["failure_signature"] = "0" * 64
            _write_state(case, changed)
            _require_blocked(case)
            _write_state(case, saved)
            assert _standalone(case)["valid"] is True
        if source == "patent" and mode == "prelaunch_then_failed":
            case.run_action("intervene", {
                "kind": "open_round", "source": "paper", "search_goal": "novelty_search",
                "round_id": "paper_live_after_recovery", "reason": "Exercise independent live work after checked historical source closure.",
            })
            case.run_action("start", {
                "agent": "paper", "round_id": "paper_live_after_recovery",
                "executor": {"mode": "coordinator", "execution_id": "independent-current-paper-work"},
            })
            blocked = _require_blocked(case)
            assert any(item["id"] == "RUNNING_TASKS" and item["status"] == "failed" for item in blocked["checks"])
            assert any(item["id"] == "RECOVERY_HISTORY" and item["status"] == "passed" for item in blocked["checks"])

    RETRIEVAL._run_v7_retrieval_scenario(after_novelty_completion=check)
