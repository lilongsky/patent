"""Checked recovery when a registered specialist never acquired a runtime.

The baseline registration and public retry tests use the real isolated CLI.
Boundary tests re-use that registration and invoke the locked state transaction;
none of these tests launches a specialist or calls a provider.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
PUBLICATION = "CN116541649A"


def _module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _cli(checkout: Path, state_path: Path, action: str, payload: dict, *, success: bool = True):
    result = subprocess.run([
        sys.executable, str(checkout / "scripts" / "coordinator_action.py"),
        "--state", str(state_path), action, "--payload-json", json.dumps(payload),
    ], capture_output=True, text=True, check=False)
    if success:
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout)
    assert result.returncode != 0, result.stdout + result.stderr
    return result.stderr


def _checkout(root: Path):
    checkout = root / "checkout"
    (checkout / "workspace").mkdir(parents=True)
    (checkout / ".git").write_text("gitdir: /private/tmp/prelaunch-controlled-worktree\n")
    shutil.copytree(ROOT / "scripts", checkout / "scripts")
    shutil.copytree(ROOT / ".codex" / "result-templates", checkout / ".codex" / "result-templates")
    shutil.copytree(ROOT / ".agents" / "skills" / "fetch-document", checkout / ".agents" / "skills" / "fetch-document")
    case = checkout / "workspace" / PUBLICATION
    initialized = subprocess.run([
        sys.executable, str(checkout / "scripts" / "start_workflow_case.py"),
        "--workspace-root", str(case), "--publication-number", PUBLICATION,
    ], capture_output=True, text=True, check=False)
    assert initialized.returncode == 0, initialized.stdout + initialized.stderr
    state_path = case / "workflow_state.json"
    _cli(checkout, state_path, "record-intent", {
        "instruction": "Controlled pre-launch cancellation with a finite provider budget.",
        "scope": "new_review", "hard_policy": {"provider_call_budget": 1},
    })
    dispatch = _cli(checkout, state_path, "start", {
        "agent": "fetch", "mode": "target_patent",
        "executor": {"mode": "specialist", "execution_id": "registered-before-launch"},
    })["dispatch"]
    return checkout, state_path, dispatch


@pytest.fixture(scope="module")
def baseline(tmp_path_factory):
    checkout, state_path, _dispatch = _checkout(tmp_path_factory.mktemp("prelaunch-baseline"))
    return json.loads(state_path.read_text()), _module(
        checkout / "scripts" / "update_workflow_state.py", "prelaunch_checked_updater",
    )


@pytest.fixture
def controlled_case(tmp_path, baseline):
    state, updater = baseline
    state = copy.deepcopy(state)
    state_path = tmp_path / "workflow_state.json"
    attempt = state["tasks"]["target_patent"]["attempts"][0]
    (tmp_path / attempt["attempt_dir"]).mkdir(parents=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    return state_path, state, updater


def _end(state_path, state, updater, **kwargs):
    return updater.end_prelaunch_v7_execution(
        state_path, kwargs.pop("expected_revision", state["revision"]),
        kwargs.pop("task_key", "target_patent"), "attempt_001",
        kwargs.pop("execution_id", "registered-before-launch"),
        "NATIVE_LAUNCH_REJECTED", "The launch request failed before creating a native execution.",
        runtime_not_started=kwargs.pop("runtime_not_started", True),
        provider_calls_not_started=kwargs.pop("provider_calls_not_started", True), **kwargs,
    )


def _save(path, state):
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def _attempt(state):
    return state["tasks"]["target_patent"]["attempts"][0]


def test_public_prelaunch_failure_then_fresh_same_input_retry(tmp_path):
    checkout, state_path, dispatch = _checkout(tmp_path)
    before = json.loads(state_path.read_text())
    original_marker = copy.deepcopy(before["running_tasks"][0])
    original_attempt = copy.deepcopy(before["tasks"]["target_patent"]["attempts"][0])
    evidence = state_path.parent / "launch-error.json"
    evidence.write_text('{"native_execution_created":false,"provider_calls_started":false}\n')
    payload = {
        "kind": "end_prelaunch_execution", "task_key": dispatch["task_key"],
        "attempt_id": dispatch["attempt_id"], "execution_id": "registered-before-launch",
        "failure_code": "NATIVE_LAUNCH_REJECTED", "reason": "The launch rejected before creating an execution.",
        "runtime_not_started": True, "provider_calls_not_started": True,
        "evidence_path": "launch-error.json", "evidence_sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
    }
    evidence_bytes = evidence.read_bytes()
    ended = _cli(checkout, state_path, "intervene", payload)
    assert ended["status"] == "prelaunch_ended"
    assert ended["terminal_status"] == "interrupted"
    after = json.loads(state_path.read_text())
    old = _attempt(after)
    assert old["status"] == after["tasks"]["target_patent"]["status"] == "interrupted"
    assert old["recovery_marker"] == original_marker
    assert "runtime_task_id" not in old and "execution_ended" not in old
    assert after["running_tasks"] == []
    assert after["provider_calls_used"] == before["provider_calls_used"] == 0
    assert after["attempts_used"] == before["attempts_used"] == 1
    for field in ("contract_version", "executor", "attempt_dir", "output_file", "role_io", "input_files", "strategy"):
        assert old[field] == original_attempt[field]
    assert evidence.read_bytes() == evidence_bytes
    state_bytes = state_path.read_bytes()
    reused = _cli(checkout, state_path, "start", {
        "agent": "fetch", "mode": "target_patent",
        "executor": {"mode": "specialist", "execution_id": "registered-before-launch"},
    }, success=False)
    assert "execution_id" in reused
    assert state_path.read_bytes() == state_bytes
    next_dispatch = _cli(checkout, state_path, "start", {
        "agent": "fetch", "mode": "target_patent",
        "executor": {"mode": "specialist", "execution_id": "fresh-after-launch-error"},
    })["dispatch"]
    assert next_dispatch["attempt_id"] == "attempt_002"
    final = json.loads(state_path.read_text())
    assert _attempt(final) == old
    assert final["tasks"]["target_patent"]["attempts"][1]["executor"]["execution_id"] == "fresh-after-launch-error"
    assert final["provider_calls_used"] == 0 and final["attempts_used"] == 2
    assert evidence.read_bytes() == evidence_bytes


def test_historical_prelaunch_receipt_survives_a_later_different_strategy_failure(tmp_path):
    checkout, state_path, dispatch = _checkout(tmp_path)
    _cli(checkout, state_path, "intervene", {
        "kind": "end_prelaunch_execution", "task_key": dispatch["task_key"],
        "attempt_id": dispatch["attempt_id"], "execution_id": "registered-before-launch",
        "failure_code": "NATIVE_LAUNCH_REJECTED", "reason": "The native launcher created no execution.",
        "runtime_not_started": True, "provider_calls_not_started": True,
    })
    old = copy.deepcopy(_attempt(json.loads(state_path.read_text())))
    second = _cli(checkout, state_path, "start", {
        "agent": "fetch", "mode": "target_patent", "strategy": {"acquisition_source": "alternative"},
        "executor": {"mode": "coordinator", "execution_id": "different-strategy-local-execution"},
    })["dispatch"]
    assert second["attempt_id"] == "attempt_002"
    _cli(checkout, state_path, "intervene", {
        "kind": "end_local_execution", "task_key": second["task_key"], "attempt_id": second["attempt_id"],
        "terminal_status": "failed", "failure_code": "ALTERNATIVE_ACQUISITION_UNAVAILABLE",
        "reason": "The alternative acquisition could not execute its provider request.",
        "provider_calls_not_started": True,
    })
    failed = json.loads(state_path.read_text())
    second_terminal = copy.deepcopy(failed["tasks"]["target_patent"]["attempts"][1])
    assert failed["tasks"]["target_patent"]["status"] == second_terminal["status"] == "failed"
    assert _attempt(failed) == old
    assert "prelaunch_failure" not in second_terminal
    third = _cli(checkout, state_path, "start", {
        "agent": "fetch", "mode": "target_patent",
        "executor": {"mode": "specialist", "execution_id": "fresh-original-strategy-execution"},
    })["dispatch"]
    assert third["attempt_id"] == "attempt_003"
    final = json.loads(state_path.read_text())
    assert _attempt(final) == old
    assert final["tasks"]["target_patent"]["attempts"][1] == second_terminal
    assert final["tasks"]["target_patent"]["attempts"][2]["strategy"] == old["strategy"] == {}
    assert final["provider_calls_used"] == 0 and final["attempts_used"] == 3


def test_changed_strategy_cannot_bypass_new_raw_evidence_on_latest_prelaunch_attempt(tmp_path):
    checkout, state_path, dispatch = _checkout(tmp_path)
    _cli(checkout, state_path, "intervene", {
        "kind": "end_prelaunch_execution", "task_key": dispatch["task_key"],
        "attempt_id": dispatch["attempt_id"], "execution_id": "registered-before-launch",
        "failure_code": "NATIVE_LAUNCH_REJECTED", "reason": "The native launcher created no execution.",
        "runtime_not_started": True, "provider_calls_not_started": True,
    })
    before = json.loads(state_path.read_text())
    state_bytes = state_path.read_bytes()
    old = copy.deepcopy(_attempt(before))
    raw = state_path.parent / old["attempt_dir"] / "unregistered-provider-raw.json"
    raw_bytes = b'{"controlled_test_provider_activity":true}\n'
    raw.write_bytes(raw_bytes)
    rejected = _cli(checkout, state_path, "start", {
        "agent": "fetch", "mode": "target_patent",
        "strategy": {"acquisition_source": "different-after-raw"},
        "executor": {"mode": "specialist", "execution_id": "fresh-id-with-changed-strategy"},
    }, success=False)
    assert "provider/raw evidence" in rejected
    assert state_path.read_bytes() == state_bytes
    after = json.loads(state_path.read_text())
    assert _attempt(after) == old
    assert len(after["tasks"]["target_patent"]["attempts"]) == 1
    assert after["running_tasks"] == []
    for counter in ("attempts_used", "provider_calls_used", "completed_substantive_rounds"):
        assert after[counter] == before[counter]
    assert raw.read_bytes() == raw_bytes
    assert not (state_path.parent / "attempts/target_patent/attempt_002").exists()


@pytest.mark.parametrize("agent", ("feature", "search", "screen", "fetch", "compare", "judge", "report", "paper", "pscreen"))
def test_nine_role_shapes_preserve_only_known_prelaunch_files(controlled_case, agent):
    path, state, updater = controlled_case
    task = state["tasks"].pop("target_patent")
    key = "target_patent" if agent == "fetch" else agent
    task["agent"] = agent
    state["tasks"][key] = task
    attempt = task["attempts"][0]
    old_dir = path.parent / attempt["attempt_dir"]
    attempt["attempt_dir"] = f"attempts/{key}/attempt_001"
    attempt["output_file"] = attempt["attempt_dir"] + ("/report.md" if agent == "report" else "/result.json")
    attempt_dir = path.parent / attempt["attempt_dir"]
    if attempt_dir != old_dir:
        attempt_dir.mkdir(parents=True)
    marker = state["running_tasks"][0]
    marker.update(task_key=key, agent=agent, attempt_dir=attempt["attempt_dir"], output_file=attempt["output_file"])
    preserved = {}
    leaves = ("result.preflight.json", "result.preflight.state.json") if agent in {"feature", "screen", "compare", "judge"} else ()
    if agent == "report":
        leaves = ("report.preflight.md", "report.preflight.json")
    if agent == "search":
        leaves = ("semantic_handoff.json",)
        semantic = attempt["attempt_dir"] + "/semantic_handoff.json"
        attempt["semantic_handoff_file"] = attempt["role_io"]["semantic_handoff_file"] = semantic
    if agent == "paper":
        attempt["log_dir"] = attempt["role_io"]["log_dir"] = attempt["attempt_dir"] + "/logs"
        (attempt_dir / "logs").mkdir()
    if agent == "screen":
        input_path = attempt["attempt_dir"] + "/inputs/candidate_input.json"
        data = b'{"candidates":[]}\n'
        (path.parent / input_path).parent.mkdir()
        (path.parent / input_path).write_bytes(data)
        attempt["input_files"].append(input_path)
        attempt["selected_inputs"].append({"kind": "screen_batch", "path": input_path, "sha256": hashlib.sha256(data).hexdigest()})
        marker["input_files"] = list(attempt["input_files"])
        preserved[input_path] = data
    for leaf in leaves:
        data = b'{}\n' if leaf.endswith(".json") else b"Mutable report draft\n"
        relative = attempt["attempt_dir"] + "/" + leaf
        (path.parent / relative).write_bytes(data)
        preserved[relative] = data
    _save(path, state)
    original_marker = copy.deepcopy(marker)
    _end(path, state, updater, task_key=key)
    after = json.loads(path.read_text())
    recorded_task = after["tasks"][key]
    recorded = recorded_task["attempts"][0]
    assert recorded["status"] == "interrupted" and recorded["recovery_marker"] == original_marker
    receipt = updater.validate_prelaunch_v7_failure(path, after, key, recorded_task, recorded)
    assert receipt["runtime_not_started"] is True and receipt["provider_calls_not_started"] is True
    assert {item["path"] for item in receipt["preserved_files"]} == set(preserved)
    for relative, data in preserved.items():
        assert (path.parent / relative).read_bytes() == data


@pytest.mark.parametrize("mutation", (
    "bound_runtime", "partial_runtime", "executor_runtime", "coordinator", "contract6", "state6", "reply", "proactive",
    "selected", "missing_marker", "duplicate_marker", "marker_executor", "marker_inputs", "attempt_path", "result_hash",
    "artifacts", "raw_receipts", "paper_receipts", "provider_used", "provider_unknown", "provider_boolean", "accounted", "unresolved", "global_provider_unknown",
))
def test_conflicting_state_rejects_without_changing_state_or_marker(controlled_case, mutation):
    path, state, updater = controlled_case
    attempt = _attempt(state)
    marker = state["running_tasks"][0]
    task = state["tasks"]["target_patent"]
    if mutation == "bound_runtime":
        for record in (attempt, marker):
            record.update(runtime_task_id="real-native-session", runtime_generation=1)
    elif mutation == "partial_runtime":
        attempt["runtime_task_id"] = None
    elif mutation == "executor_runtime":
        attempt["executor"]["runtime_task_id"] = "real-native-session"
    elif mutation == "coordinator":
        attempt["executor"]["mode"] = "coordinator"
    elif mutation == "contract6":
        attempt["contract_version"] = marker["contract_version"] = 6
    elif mutation == "state6":
        state["contract_version"] = 6
    elif mutation == "reply":
        task["reply_round_id"] = "oa_01_reply"
    elif mutation == "proactive":
        attempt["mode"] = "proactive_amendment"
    elif mutation == "selected":
        task["selected_attempt"] = "attempt_001"
    elif mutation == "missing_marker":
        state["running_tasks"] = []
    elif mutation == "duplicate_marker":
        state["running_tasks"].append(copy.deepcopy(marker))
    elif mutation == "marker_executor":
        marker["executor"] = {"mode": "specialist", "execution_id": "some-other-execution"}
    elif mutation == "marker_inputs":
        marker["input_files"] = ["unknown.json"]
    elif mutation == "attempt_path":
        attempt["attempt_dir"] = marker["attempt_dir"] = "attempts/another_task/attempt_001"
    elif mutation == "result_hash":
        attempt["result_sha256"] = None
    elif mutation == "artifacts":
        attempt["artifact_files"] = ["provider_raw.json"]
    elif mutation == "raw_receipts":
        attempt["retrieval_artifacts"] = [{"path": "raw.json", "sha256": "a" * 64}]
    elif mutation == "paper_receipts":
        attempt["paper_evidence_artifacts"] = [{"path": "raw.json", "sha256": "a" * 64}]
    elif mutation == "provider_used":
        attempt["provider_calls_used"] = 1
    elif mutation == "provider_unknown":
        attempt["provider_calls_used"] = None
    elif mutation == "provider_boolean":
        attempt["provider_calls_used"] = False
    elif mutation == "accounted":
        attempt["provider_calls_accounted"] = 1
    elif mutation == "unresolved":
        attempt["provider_calls_unresolved"] = 1
    elif mutation == "global_provider_unknown":
        state["provider_calls_used"] = None
    _save(path, state)
    before = path.read_bytes()
    with pytest.raises((ValueError, OSError)):
        _end(path, state, updater)
    assert path.read_bytes() == before


@pytest.mark.parametrize("leaf", ("result.json", "raw/epo.json", "logs/paper_call_capture.json", "evidence/query.json", "fulltext.md", "candidate.md"))
def test_unregistered_existing_provider_evidence_cannot_claim_not_started(controlled_case, leaf):
    path, state, updater = controlled_case
    attempt = _attempt(state)
    provider = path.parent / attempt["attempt_dir"] / leaf
    provider.parent.mkdir(parents=True, exist_ok=True)
    provider.write_bytes(b"immutable provider activity\n")
    if leaf.startswith("logs/"):
        attempt["log_dir"] = attempt["role_io"]["log_dir"] = attempt["attempt_dir"] + "/logs"
    if leaf.startswith("evidence/"):
        attempt["role_io"]["web_receipt_dir"] = attempt["attempt_dir"] + "/evidence"
    _save(path, state)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="official result|provider/raw evidence"):
        _end(path, state, updater)
    assert path.read_bytes() == before
    assert provider.read_bytes() == b"immutable provider activity\n"


def test_registration_directory_creation_failure_can_be_terminalized(controlled_case):
    path, state, updater = controlled_case
    (path.parent / _attempt(state)["attempt_dir"]).rmdir()
    _end(path, state, updater)
    after = json.loads(path.read_text())
    assert _attempt(after)["status"] == "interrupted"
    assert not (path.parent / _attempt(after)["attempt_dir"]).exists()


@pytest.mark.parametrize("kwargs", (
    {"runtime_not_started": False}, {"provider_calls_not_started": False}, {"runtime_not_started": 1},
    {"execution_id": "unknown"}, {"evidence_path": "launch.json"}, {"evidence_sha256": "0" * 64},
    {"expected_revision": 0},
))
def test_assertions_identity_evidence_and_stale_revision_fail_closed(controlled_case, kwargs):
    path, state, updater = controlled_case
    before = path.read_bytes()
    with pytest.raises(ValueError):
        _end(path, state, updater, **kwargs)
    assert path.read_bytes() == before


def test_raw_file_cannot_be_exempted_as_launch_evidence(controlled_case):
    path, state, updater = controlled_case
    relative = _attempt(state)["attempt_dir"] + "/result.preflight.json"
    (path.parent / relative).write_bytes(b'{}\n')
    # Even a known mutable file cannot be renamed semantically into failure
    # evidence. Native-launch error evidence belongs to coordinator scope.
    before = path.read_bytes()
    with pytest.raises(ValueError):
        _end(path, state, updater, evidence_path=relative, evidence_sha256=hashlib.sha256(b'{}\n').hexdigest())
    assert path.read_bytes() == before


def test_checked_prelaunch_receipt_cannot_be_forged_removed_or_changed(controlled_case):
    path, state, updater = controlled_case
    base = "/tasks/target_patent/attempts/0/prelaunch_failure"
    before = path.read_bytes()
    with pytest.raises(ValueError, match="checked v7 pre-launch"):
        updater.update_state(path, state["revision"], [{"op": "add", "path": base, "value": {"runtime_not_started": True}}])
    assert path.read_bytes() == before
    _end(path, state, updater)
    after = json.loads(path.read_text())
    before = path.read_bytes()
    for operation in (
        {"op": "remove", "path": base},
        {"op": "replace", "path": base + "/reason", "value": "changed"},
    ):
        with pytest.raises(ValueError, match="immutable checked recovery"):
            updater.update_state(path, after["revision"], [operation])
        assert path.read_bytes() == before


def test_provider_evidence_appearing_before_commit_rolls_back_state(controlled_case, monkeypatch):
    path, state, updater = controlled_case
    original = updater._prelaunch_files_snapshot
    calls = 0
    provider = path.parent / _attempt(state)["attempt_dir"] / "late-raw.json"

    def racing(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            provider.write_bytes(b"provider activity arrived\n")
        return original(*args)

    monkeypatch.setattr(updater, "_prelaunch_files_snapshot", racing)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="provider/raw evidence"):
        _end(path, state, updater)
    assert path.read_bytes() == before
    assert provider.read_bytes() == b"provider activity arrived\n"


def test_later_provider_evidence_invalidates_prelaunch_retry_receipt(controlled_case):
    path, state, updater = controlled_case
    _end(path, state, updater)
    after = json.loads(path.read_text())
    provider = path.parent / _attempt(after)["attempt_dir"] / "late-raw.json"
    provider.write_bytes(b"provider activity appeared after asserted no launch\n")
    with pytest.raises(ValueError, match="provider/raw evidence"):
        updater.validate_prelaunch_v7_failure(path, after, "target_patent", after["tasks"]["target_patent"], _attempt(after))


@pytest.mark.parametrize("conflict", ("selected", "task_running", "unmarked_running_attempt", "running_marker"))
def test_historical_receipt_cannot_authorize_takeover_of_current_live_or_selected_work(controlled_case, conflict):
    path, state, updater = controlled_case
    _end(path, state, updater)
    after = json.loads(path.read_text())
    task = after["tasks"]["target_patent"]
    old = _attempt(after)
    task["status"] = "failed"
    if conflict == "selected":
        task["selected_attempt"] = "attempt_002"
    elif conflict == "task_running":
        task["status"] = "running"
    elif conflict == "unmarked_running_attempt":
        task["attempts"].append({"attempt_id": "attempt_002", "status": "running"})
    elif conflict == "running_marker":
        after["running_tasks"].append({"task_key": "target_patent", "attempt_id": "attempt_002", "status": "running"})
    with pytest.raises(ValueError, match="unselected|running attempt or marker"):
        updater.validate_prelaunch_v7_failure(path, after, "target_patent", task, old)


@pytest.mark.parametrize("kind", ("attempt_directory", "output_file", "preserved_input_hardlink"))
def test_untrusted_attempt_paths_are_rejected_without_following_them(controlled_case, kind):
    path, state, updater = controlled_case
    attempt = _attempt(state)
    attempt_dir = path.parent / attempt["attempt_dir"]
    outside = path.parent / "outside-evidence.txt"
    outside.write_bytes(b"outside bytes remain unchanged\n")
    if kind == "attempt_directory":
        attempt_dir.rmdir()
        attempt_dir.symlink_to(path.parent, target_is_directory=True)
    elif kind == "output_file":
        (path.parent / attempt["output_file"]).symlink_to(outside)
    else:
        import os
        relative = attempt["attempt_dir"] + "/input.txt"
        os.link(outside, path.parent / relative)
        attempt["input_files"].append(relative)
        attempt["selected_inputs"].append({"kind": "frozen_input", "path": relative, "sha256": hashlib.sha256(outside.read_bytes()).hexdigest()})
        state["running_tasks"][0]["input_files"] = list(attempt["input_files"])
    _save(path, state)
    before = path.read_bytes()
    with pytest.raises((ValueError, OSError)):
        _end(path, state, updater)
    assert path.read_bytes() == before
    assert outside.read_bytes() == b"outside bytes remain unchanged\n"
