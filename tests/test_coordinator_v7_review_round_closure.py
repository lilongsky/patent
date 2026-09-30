"""Public CLI regressions for the independent PR17 round-lifecycle review."""

from __future__ import annotations

import copy
import json
from contextlib import contextmanager

import pytest

from tests import test_coordinator_v7_newcase_round_closure as C
from tests import test_coordinator_v7_paper_failure as PF


GAP = PF.FIXTURE.GAP


def _snapshot(case):
    files, directories, links = {}, set(), {}
    for path in case.case.rglob("*"):
        relative = str(path.relative_to(case.case))
        if path.is_symlink():
            links[relative] = str(path.readlink())
        elif path.is_file():
            files[relative] = path.read_bytes()
        elif path.is_dir():
            directories.add(relative)
    return files, directories, links


@contextmanager
def _paper_failure_case():
    fixture = PF.CoordinatorV7PaperFailureTest()
    fixture.setUp()
    try:
        yield fixture
    finally:
        fixture.tearDown()


def _close_no_output(case, dispatch, source, *, reason="Close this exact failed source."):
    attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1]
    receipt = {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
               "failure_signature": attempt["failure_signature"]}
    result = case.run_action("intervene", {
        "kind": "close_round" if source == "patent" else "close_paper_round",
        "round_id": dispatch["round_id"], "source_status": "failed",
        "terminal_receipt": receipt, "reason": reason,
    })
    return result, receipt


def _second_paper_failure(fixture, *, preserve_unknown=False):
    case = fixture.case
    old_round_id, old_task_key = fixture.round_id, fixture.task_key
    old_marker = copy.deepcopy(next(item for item in case.read_state()["running_tasks"]
                                    if item.get("task_key") == old_task_key))
    if preserve_unknown:
        case.run_action("record-intent", {"scope": "new_review", "instruction": "Review within the recorded provider budget.",
                                          "hard_policy": {"provider_call_budget": 20}})
    case.run_action("intervene", {
        "kind": "end_local_execution", "task_key": fixture.task_key, "attempt_id": fixture.attempt_id,
        "failure_code": "NO_OUTPUT_FAILURE", "provider_calls_not_started": not preserve_unknown,
        "reason": "The first Paper execution ended without an official result.",
    })
    _close_no_output(case, fixture.dispatch, "paper")
    closed = case.read_state()
    old_round = copy.deepcopy(closed["paper_rounds"][old_round_id])
    old_attempt = copy.deepcopy(closed["tasks"][old_task_key]["attempts"][-1])
    if preserve_unknown:
        assert old_attempt["provider_calls_unresolved"] == 20
        case.run_action("record-intent", {"scope": "new_review", "instruction": "Authorize a separate next Paper round.",
                                          "hard_policy": {"provider_call_budget": 40}})
    fixture.round_id = "paper_round_002"
    fixture.fixture.open_paper_round(fixture.round_id, "novelty_search")
    fixture.dispatch = case.run_action("start", {
        "agent": "paper", "round_id": fixture.round_id,
        "executor": {"mode": "coordinator", "execution_id": "second-paper-service-failure"},
        "strategy": {"query_plan": "changed plan"},
    })["dispatch"]
    fixture.task_key, fixture.attempt_id = fixture.dispatch["task_key"], fixture.dispatch["attempt_id"]
    fixture.attempt = case.read_state()["tasks"][fixture.task_key]["attempts"][-1]
    fixture.attempt_dir = fixture.attempt["attempt_dir"]
    _result, files = fixture.prepare_failure()
    return old_round_id, old_task_key, old_round, old_attempt, old_marker, files


def test_later_typed_paper_failure_replaces_only_closed_loop_and_preserves_unknown_budget():
    with _paper_failure_case() as fixture:
        case = fixture.case
        old_id, old_key, old_round, old_attempt, _marker, files = _second_paper_failure(fixture, preserve_unknown=True)
        ended = fixture.end()
        assert ended["status"] == "execution_ended"
        state = case.read_state()
        task = state["tasks"][fixture.task_key]
        attempt = task["attempts"][-1]
        assert task["status"] == attempt["status"] == "failed"
        assert task["selected_attempt"] is None
        assert state["paper_rounds"][fixture.round_id]["status"] == "failed"
        assert state["paper_search_loops"]["novelty_search"] == {
            "status": "failed", "round_id": fixture.round_id,
            "termination_reason": "failed_mcp_unavailable", "coverage_complete": False,
        }
        assert state["paper_rounds"][old_id] == old_round
        assert state["tasks"][old_key]["attempts"][-1] == old_attempt
        assert old_attempt["provider_calls_unresolved"] == 20
        assert state["provider_calls_used"] == attempt["provider_calls_used"] == 0
        assert not any(item.get("task_key") == fixture.task_key for item in state["running_tasks"])
        for relative, data in files.items():
            assert (case.case / relative).read_bytes() == data
        before = _snapshot(case)
        case.run_action("intervene", {"kind": "close_paper_round", "round_id": fixture.round_id,
                                     "source_status": "failed", "reason": "An official typed failure is already closed.",
                                     "terminal_receipt": {"task_key": fixture.task_key, "attempt_id": fixture.attempt_id,
                                                          "failure_signature": attempt["failure_signature"]}}, success=False)
        assert _snapshot(case) == before


@pytest.mark.parametrize("active", ["loop", "round", "task", "attempt", "marker"])
def test_typed_paper_failure_cannot_overwrite_active_or_inconsistent_prior_source(active):
    with _paper_failure_case() as fixture:
        case = fixture.case
        old_id, old_key, _round, _attempt, marker, _files = _second_paper_failure(fixture)
        state = case.read_state()
        if active == "loop":
            state["paper_search_loops"]["novelty_search"]["status"] = "running"
        elif active == "round":
            state["paper_rounds"][old_id]["status"] = "registered"
        elif active == "task":
            state["tasks"][old_key]["status"] = "running"
        elif active == "attempt":
            state["tasks"][old_key]["attempts"][-1]["status"] = "running"
        else:
            state["running_tasks"].append(marker)
        C._write_json(case.state_path, state)
        before = _snapshot(case)
        denied = fixture.end(success=False)
        assert "cannot replace an active or inconsistent prior source" in denied["error"]
        assert _snapshot(case) == before


@contextmanager
def _selected_source(source):
    if source == "patent":
        with C._case() as (case, raw):
            dispatch = C._start(case)
            C._assemble_ordinary(case, raw, dispatch)
            case.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]})
            yield case, dispatch
    else:
        fixture = PF.FIXTURE.CoordinatorV7PaperDispatchTest()
        fixture.setUp()
        try:
            round_id = "paper_review"
            fixture.run_paper_then_pscreen(round_id, need_fulltext=[])
            task_key = f"paper:{round_id}"
            yield fixture.case, {"task_key": task_key, "attempt_id": "attempt_001", "round_id": round_id}
        finally:
            fixture.tearDown()


@pytest.mark.parametrize("source", ["patent", "paper"])
def test_closed_source_reopen_rejects_before_clearing_selection_or_changing_files(source):
    with _selected_source(source) as (case, dispatch):
        close = {"kind": "close_round" if source == "patent" else "close_paper_round",
                 "round_id": dispatch["round_id"], "reason": "Close this validated source."}
        if source == "patent":
            close["disposition"] = "no_candidates"
        case.run_action("intervene", close)
        before = _snapshot(case)
        selected = copy.deepcopy(case.read_state()["tasks"][dispatch["task_key"]])
        denied = case.run_action("intervene", {"kind": "reopen_selection", "task_key": dispatch["task_key"],
                                              "reason": "Use a changed strategy."}, success=False)
        assert "register a new round" in denied["error"]
        assert _snapshot(case) == before
        assert case.read_state()["tasks"][dispatch["task_key"]] == selected
        if source == "paper":
            # The source guard must retain the independent PScreen re-review path.
            key = f"pscreen:{dispatch['round_id']}"
            previous = copy.deepcopy(case.read_state()["tasks"][key]["attempts"][-1])
            case.run_action("intervene", {"kind": "reopen_selection", "task_key": key,
                                          "reason": "Recheck screening on the preserved selected Paper."})
            next_dispatch = case.run_action("start", {"agent": "pscreen", "round_id": dispatch["round_id"],
                                                      "executor": {"mode": "coordinator"}})["dispatch"]
            assert next_dispatch["attempt_id"] == "attempt_002"
            assert case.read_state()["tasks"][key]["attempts"][0] == previous


@pytest.mark.parametrize("source", ["patent", "paper"])
def test_open_source_selection_can_reopen_and_start_changed_plan(source):
    with _selected_source(source) as (case, dispatch):
        old_attempt = copy.deepcopy(case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1])
        reopened = case.run_action("intervene", {"kind": "reopen_selection", "task_key": dispatch["task_key"],
                                                "reason": "Recheck this still-open source."})
        assert reopened["status"] == "reopened"
        next_dispatch = case.run_action("start", {"agent": "search" if source == "patent" else "paper",
                                                  "round_id": dispatch["round_id"],
                                                  "executor": {"mode": "coordinator"},
                                                  "strategy": {"query_plan": "changed plan"}})["dispatch"]
        assert next_dispatch["attempt_id"] == "attempt_002"
        task = case.read_state()["tasks"][dispatch["task_key"]]
        assert task["status"] == "running" and task["selected_attempt"] is None
        assert task["attempts"][0] == old_attempt


def test_closed_round_screen_can_still_reopen_and_start():
    def check(case, _compare, _attempt, _raw):
        state = case.read_state()
        assert state["rounds"]["round_001"]["status"] == "completed"
        key = state["rounds"]["round_001"]["screen_task_keys"][0]
        previous = copy.deepcopy(state["tasks"][key]["attempts"][-1])
        case.run_action("intervene", {"kind": "reopen_selection", "task_key": key,
                                      "reason": "Recheck the selected screening evidence."})
        dispatch = case.run_action("start", {"agent": "screen", "task_key": key, "round_id": "round_001",
                                             "executor": {"mode": "coordinator"}})["dispatch"]
        assert dispatch["attempt_id"] == "attempt_002"
        assert case.read_state()["tasks"][key]["attempts"][0] == previous

    C.RETRIEVAL._run_v7_retrieval_scenario(after_novelty_completion=check)


def _end_prelaunch_without_directory(case, source):
    dispatch = C._start(case, source, specialist=True)
    attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1]
    (case.case / attempt["attempt_dir"]).rmdir()
    case.run_action("intervene", {"kind": "end_prelaunch_execution", "task_key": dispatch["task_key"],
                                 "attempt_id": dispatch["attempt_id"], "execution_id": attempt["executor"]["execution_id"],
                                 "failure_code": "ATTEMPT_DIRECTORY_CREATION_FAILED",
                                 "reason": "Directory creation failed before invocation.",
                                 "runtime_not_started": True, "provider_calls_not_started": True})
    return dispatch


@pytest.mark.parametrize("source", ["patent", "paper"])
def test_checked_prelaunch_source_closes_without_recreating_missing_registration_directory(source):
    with C._case() as (case, _raw):
        dispatch = _end_prelaunch_without_directory(case, source)
        ended = case.read_state()
        attempt = copy.deepcopy(ended["tasks"][dispatch["task_key"]]["attempts"][-1])
        assert not (case.case / attempt["attempt_dir"]).exists()
        closed, receipt = _close_no_output(case, dispatch, source)
        assert closed["source_status"] == "failed"
        state = case.read_state()
        assert state["tasks"][dispatch["task_key"]]["attempts"][-1] == attempt
        assert state["provider_calls_used"] == ended["provider_calls_used"] == 0
        assert not (case.case / attempt["attempt_dir"]).exists()
        GAP.validate_no_output_source_terminal(case.case, state, source, dispatch["round_id"], receipt, closed_round=True)
        with pytest.raises(ValueError, match="latest terminal"):
            GAP.validate_no_output_source_terminal(case.case, state, source, dispatch["round_id"], receipt)
        case.run_action("intervene", {"kind": "open_round", "source": source, "search_goal": "novelty_search",
                                     "round_id": "after_prelaunch", "reason": "Register a separate source after the checked failure."})
        following = case.run_action("start", {"agent": "search" if source == "patent" else "paper",
                                              "round_id": "after_prelaunch", "executor": {"mode": "coordinator"}})["dispatch"]
        case.run_action("intervene", {"kind": "end_local_execution", "task_key": following["task_key"],
                                     "attempt_id": following["attempt_id"], "failure_code": "NEXT_SOURCE_FAILED",
                                     "provider_calls_not_started": True, "reason": "The separate local source ended without output."})
        _close_no_output(case, following, source)
        assert case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1] == attempt
        assert not (case.case / attempt["attempt_dir"]).exists()


@pytest.mark.parametrize("source", ["patent", "paper"])
@pytest.mark.parametrize("conflict", ["proof", "symlink", "official_output", "provider_file", "frozen_input"])
def test_missing_directory_exception_requires_intact_prelaunch_proof_and_no_conflicting_evidence(source, conflict):
    with C._case() as (case, _raw):
        dispatch = _end_prelaunch_without_directory(case, source)
        state = case.read_state()
        attempt = state["tasks"][dispatch["task_key"]]["attempts"][-1]
        request = C._close_failure(dispatch, attempt, source)
        directory = case.case / attempt["attempt_dir"]
        if conflict == "proof":
            attempt["prelaunch_failure"]["runtime_not_started"] = False
            C._write_json(case.state_path, state)
        elif conflict == "symlink":
            directory.symlink_to(case.case / "attempts/feature/attempt_001", target_is_directory=True)
        elif conflict == "official_output":
            C._write_json(case.case / attempt["output_file"], {"status": "completed"})
        elif conflict == "provider_file":
            C._write_json(directory / "evidence/raw.json", {"provider": "epo", "status": "error"})
        else:
            path = case.case / attempt["selected_inputs"][0]["path"]
            path.write_bytes(path.read_bytes() + b"\n")
        before = _snapshot(case)
        case.run_action("intervene", request, success=False)
        assert _snapshot(case) == before


@pytest.mark.parametrize("source", ["patent", "paper"])
def test_ordinary_local_failure_cannot_use_missing_directory_prelaunch_exception(source):
    with C._case() as (case, _raw):
        dispatch = C._start(case, source)
        case.run_action("intervene", {"kind": "end_local_execution", "task_key": dispatch["task_key"],
                                     "attempt_id": dispatch["attempt_id"], "failure_code": "LOCAL_NO_OUTPUT_FAILURE",
                                     "provider_calls_not_started": True, "reason": "A local execution ended."})
        attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1]
        (case.case / attempt["attempt_dir"]).rmdir()
        before = _snapshot(case)
        denied = case.run_action("intervene", C._close_failure(dispatch, attempt, source), success=False)
        assert "output or frozen inputs are invalid" in denied["error"]
        assert _snapshot(case) == before


@pytest.mark.parametrize("source", ["patent", "paper"])
def test_closed_source_proof_requires_unique_matching_decision_and_terminal_integrity(source):
    with C._case() as (case, _raw):
        dispatch = C._start(case, source)
        case.run_action("intervene", {"kind": "end_local_execution", "task_key": dispatch["task_key"],
                                     "attempt_id": dispatch["attempt_id"], "terminal_status": "interrupted",
                                     "failure_code": "LOCAL_CANCELLED", "provider_calls_not_started": True,
                                     "reason": "The local source was cancelled before a provider call."})
        _closed, receipt = _close_no_output(case, dispatch, source)
        state = case.read_state()
        GAP.validate_no_output_source_terminal(case.case, state, source, dispatch["round_id"], receipt, closed_round=True)
        kind = "close_round" if source == "patent" else "close_paper_round"
        decision = next(item for item in state["coordination"]["decisions"]
                        if item.get("kind") == kind and item.get("round_id") == dispatch["round_id"])
        for change in ("missing", "duplicate", "receipt", "status", "signature", "live", "downstream"):
            forged = copy.deepcopy(state)
            decisions = forged["coordination"]["decisions"]
            if change == "missing":
                decisions.remove(decision)
            elif change == "duplicate":
                decisions.append(copy.deepcopy(decision))
            elif change == "receipt":
                next(item for item in decisions if item == decision)["terminal_receipt"]["failure_signature"] = "0" * 64
            elif change == "status":
                forged["rounds" if source == "patent" else "paper_rounds"][dispatch["round_id"]]["status"] = "registered"
            elif change == "signature":
                forged["tasks"][dispatch["task_key"]]["attempts"][-1]["failure_signature"] = "0" * 64
            elif change == "live":
                forged["running_tasks"].append({"task_key": dispatch["task_key"]})
            else:
                forged["tasks"]["forged_screen"] = {
                    "agent": "screen" if source == "patent" else "pscreen", "status": "failed",
                    "round_id": dispatch["round_id"], "attempts": [],
                }
            with pytest.raises(ValueError):
                GAP.validate_no_output_source_terminal(case.case, forged, source, dispatch["round_id"], receipt, closed_round=True)
        assert case.read_state() == state
