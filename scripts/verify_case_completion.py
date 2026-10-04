#!/usr/bin/env python3
"""Read-only, case-level acceptance for a contract-6 or contract-7 workflow.

``validate_workflow_contract.py`` remains the authoritative per-file and
cross-file validator.  This module adds the final semantic gate that the
workflow state itself must be quiescent and that the selected Fetch,
Feature, Judge, and Report chain is the chain actually delivered at the case
root.  It deliberately follows only state pointers; it does not discover
results by scanning attempts or by choosing a newest file.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping


ROOT = Path(__file__).resolve().parents[1]
VALIDATOR_PATH = ROOT / "scripts" / "validate_workflow_contract.py"
VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "verify_case_completion_workflow_validator", VALIDATOR_PATH
)
if VALIDATOR_SPEC is None or VALIDATOR_SPEC.loader is None:  # pragma: no cover - packaging failure
    raise RuntimeError(f"cannot load {VALIDATOR_PATH}")
VALIDATOR = importlib.util.module_from_spec(VALIDATOR_SPEC)
VALIDATOR_SPEC.loader.exec_module(VALIDATOR)


RECEIPT_SCHEMA = "case-completion-receipt-v1"
RESULT_SCHEMA = "case-completion-result-v1"
TERMINAL_ATTEMPT_STATUSES = {"completed", "late_completed"}
TARGET_PROJECTION_TERMINAL_STATUSES = TERMINAL_ATTEMPT_STATUSES | {"success"}
ACTIVE_STATUSES = {
    "pending",
    "queued",
    "running",
    "waiting",
    "in_progress",
    "registered",
    "c_running",
    "d_running",
    "f_running",
    "a_running",
    "interrupted",
}
ROUND_TERMINAL_STATUSES = {"a_confirmed", "completed", "failed", "abandoned"}
DOCUMENT_F_TERMINAL_STATUSES = {"success", "partial", "failed", "abandoned"}
DOCUMENT_A_TERMINAL_STATUSES = {"completed", "failed", "abandoned"}
TERMINAL_LOOP_STATUSES = {
    # ``not_started`` is a closed no-work state for an optional source/goal;
    # the independent gate still rejects pending/running/registered states.
    "not_started",
    "completed",
    "failed",
    "blocked",
    "not_needed",
    "abandoned",
    "resolved",
    "closed",
    "complete",
    "success",
    "none",
}
TERMINAL_BARRIER_STATUSES = {
    "resolved",
    "closed",
    "completed",
    "complete",
    "not_needed",
    "not_required",
    "failed",
    "abandoned",
    "success",
    "none",
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _relative(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


class _Audit:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.errors: list[dict[str, Any]] = []
        self.checks: list[dict[str, Any]] = []

    def passed(self, check_id: str, message: str) -> None:
        self.checks.append({"id": check_id, "status": "passed", "message": message})

    def failed(self, check_id: str, message: str, path: str | Path | None = None) -> None:
        item: dict[str, Any] = {
            "id": check_id,
            "status": "failed",
            "message": message,
        }
        if path is not None:
            item["path"] = str(path) if isinstance(path, str) else _relative(path, self.root)
        self.checks.append(item)
        self.errors.append({"code": check_id, "message": message, **({"path": item["path"]} if "path" in item else {})})


def _safe_path(root: Path, value: object, audit: _Audit, check_id: str, label: str) -> Path | None:
    path = VALIDATOR.resolve_under(root, value, label, [])
    if path is None or path.is_symlink():
        audit.failed(check_id, f"{label}: path is missing or is a symlink", path or label)
        return None
    try:
        resolved_root = root.resolve()
        resolved = path.resolve()
        resolved.relative_to(resolved_root)
    except (OSError, ValueError) as exc:
        audit.failed(check_id, f"{label}: path escapes the task workspace ({exc})", path)
        return None
    return path


def _read_json(root: Path, value: object, audit: _Audit, check_id: str, label: str) -> tuple[Path | None, dict[str, Any] | None]:
    path = _safe_path(root, value, audit, check_id, label)
    if path is None or not path.is_file():
        if path is not None:
            audit.failed(check_id, f"{label}: file does not exist", path)
        return path, None
    errors: list[str] = []
    payload = VALIDATOR.load_json(path, errors)
    if errors or not isinstance(payload, dict):
        audit.failed(check_id, f"{label}: unreadable JSON" + (f" ({errors[0]})" if errors else ""), path)
        return path, None
    return path, payload


def _task_attempt(
    root: Path,
    state: Mapping[str, Any],
    task_key: str,
    audit: _Audit,
    *,
    required_agent: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, Path | None, dict[str, Any] | None]:
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, Mapping) else None
    if not isinstance(task, dict):
        audit.failed("TASK_SELECTION", f"required task {task_key!r} is missing", f"workflow_state.json#/tasks/{task_key}")
        return None, None, None, None
    if task.get("agent") != required_agent:
        audit.failed("TASK_SELECTION", f"task {task_key!r} must have agent={required_agent!r}", f"workflow_state.json#/tasks/{task_key}/agent")
    selected = task.get("selected_attempt")
    attempts = task.get("attempts")
    matches = [item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == selected] if isinstance(attempts, list) else []
    if not isinstance(selected, str) or len(matches) != 1:
        audit.failed("TASK_SELECTION", f"task {task_key!r} must select exactly one registered attempt", f"workflow_state.json#/tasks/{task_key}/selected_attempt")
        return task, None, None, None
    attempt = matches[0]
    if attempt.get("status") not in TERMINAL_ATTEMPT_STATUSES:
        audit.failed("TASK_ATTEMPT_ACTIVE", f"selected {task_key!r}/{selected} is not terminal", f"workflow_state.json#/tasks/{task_key}/attempts")
    output_file = attempt.get("output_file")
    output_path = _safe_path(root, output_file, audit, "RESULT_POINTER", f"selected {task_key} output")
    if output_path is None or not output_path.is_file():
        if output_path is not None:
            audit.failed("RESULT_POINTER", f"selected {task_key} output is missing", output_path)
        return task, attempt, output_path, None
    result = VALIDATOR.load_json(output_path, [])
    if not isinstance(result, dict):
        audit.failed("RESULT_JSON", f"selected {task_key} output is not a JSON object", output_path)
        return task, attempt, output_path, None
    if result.get("task_key") != task_key or result.get("attempt_id") != selected:
        audit.failed("RESULT_IDENTITY", f"selected {task_key} result identity does not match state", output_path)
    _check_result_hash(attempt, output_path, audit, f"selected {task_key}")
    return task, attempt, output_path, result


def _check_result_hash(attempt: Mapping[str, Any], path: Path, audit: _Audit, label: str) -> None:
    expected = attempt.get("result_sha256")
    if not isinstance(expected, str) or VALIDATOR.SHA256_RE.fullmatch(expected) is None:
        audit.failed("RESULT_HASH", f"{label}: result_sha256 must be a SHA-256", path)
        return
    actual = _sha256(path)
    if expected != actual:
        audit.failed("RESULT_HASH", f"{label}: result_sha256 does not match output bytes", path)
    else:
        audit.passed("RESULT_HASH", f"{label}: registered result hash matches output bytes")


def _successful_recovery_successor(
    root: Path, state: dict[str, Any], task_key: str,
    task: dict[str, Any], interrupted: dict[str, Any],
) -> str | None:
    """Use only a later, strictly validated selected business result.

    The caller additionally requires the complete workspace business validator
    to pass. Hashes, exact identity and current frozen inputs are rechecked here
    so a terminal status or completion message is never sufficient evidence.
    """
    selected = task.get("selected_attempt")
    if not isinstance(selected, str) or task.get("status") not in TERMINAL_ATTEMPT_STATUSES:
        return None
    attempts = task.get("attempts", [])
    matches = [item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == selected]
    if len(matches) != 1:
        return None
    successor = matches[0]
    updater = VALIDATOR.STATE_UPDATER
    old_id = updater.ATTEMPT_ID_RE.fullmatch(interrupted.get("attempt_id", ""))
    new_id = updater.ATTEMPT_ID_RE.fullmatch(selected)
    if (old_id is None or new_id is None or int(new_id.group(1)) <= int(old_id.group(1))
            or successor.get("contract_version") != 7
            or successor.get("status") not in TERMINAL_ATTEMPT_STATUSES):
        return None
    updater.WORKFLOW_V7.validate_frozen_io(root, state, successor)
    snapshot = updater.REPLY_SECURITY.read_relative(root, successor.get("output_file"), "selected recovery successor")
    if snapshot.digest != successor.get("result_sha256"):
        raise ValueError("selected recovery successor result hash differs from its registered bytes")
    if task.get("agent") == "report":
        errors: list[str] = []
        VALIDATOR.validate_report_markdown(snapshot.path, errors, state=state, task_dir=root, strict=True)
        if errors:
            raise ValueError("selected recovery Report failed strict validation: " + errors[0])
    else:
        result = json.loads(snapshot.data.decode("utf-8"))
        if (not isinstance(result, dict) or result.get("task_key") != task_key
                or result.get("attempt_id") != selected):
            raise ValueError("selected recovery successor result identity differs from its registration")
        status = result.get("status")
        successful = status == ("success" if task.get("agent") == "fetch" else "completed")
        if task.get("agent") == "search" and status == "partial" and result.get("outcome") == "accepted":
            successful = True
        if not successful:
            raise ValueError("selected recovery successor is not a successful business result")
    return selected


def _automatic_paper_failure_recovery(
    root: Path, state: dict[str, Any], task_key: str,
    task: dict[str, Any], interrupted: dict[str, Any],
) -> str | None:
    """Recheck the existing typed Paper failure's automatic source closure.

    This is called only after the interrupted registration's complete pure
    pre-launch proof passes. It does not make the failed result selectable or
    count it as coverage, and it does not invent an explicit close decision.
    """
    attempts = task.get("attempts", [])
    terminal = attempts[-1] if isinstance(attempts, list) and attempts else None
    if (task.get("agent") != "paper" or task.get("status") != "failed"
            or task.get("selected_attempt") is not None or not isinstance(terminal, dict)
            or terminal.get("status") != "failed" or terminal.get("result_sha256") is None):
        return None
    updater = VALIDATOR.STATE_UPDATER
    round_id = interrupted.get("paper_round_id")
    round_state = state.get("paper_rounds", {}).get(round_id)
    old_id = updater.ATTEMPT_ID_RE.fullmatch(interrupted.get("attempt_id", ""))
    terminal_name = terminal.get("attempt_id")
    terminal_id = updater.ATTEMPT_ID_RE.fullmatch(terminal_name) if isinstance(terminal_name, str) else None
    positions = [index for index, item in enumerate(attempts) if isinstance(item, dict)
                 and item.get("attempt_id") in {interrupted.get("attempt_id"), terminal.get("attempt_id")}]
    if (not isinstance(round_state, dict) or round_state.get("source") != "paper"
            or round_state.get("status") != "failed" or round_state.get("paper_task_key") != task_key
            or task_key != f"paper:{round_id}" or task.get("paper_round_id") != round_id
            or terminal.get("contract_version") != 7 or terminal.get("paper_round_id") != round_id
            or old_id is None or terminal_id is None or int(terminal_id.group(1)) <= int(old_id.group(1))
            or len(positions) != 2 or attempts[positions[0]] is not interrupted or positions[-1] != len(attempts) - 1):
        raise ValueError("automatic Paper closure is not the later exact failure of this pre-launch source")
    ending = terminal.get("execution_ended")
    executor = terminal.get("executor")
    if (not isinstance(ending, dict) or ending.get("status") != "stopped"
            or not isinstance(executor, dict) or terminal.get("prelaunch_failure") is not None):
        raise ValueError("automatic Paper closure lacks a checked terminal execution")
    _attempt_dir, _output = updater.REPLY_SECURITY.validate_root_selected_attempt(
        root, task_key, terminal["attempt_id"], terminal.get("attempt_dir"), terminal.get("output_file"),
        label="automatic Paper service failure",
    )
    updater.WORKFLOW_V7.validate_frozen_io(root, state, terminal, require_current_selection=False)
    official = updater.REPLY_SECURITY.read_relative(root, terminal["output_file"], "automatic Paper failure result")
    result = updater.REPLY_SECURITY.parse_json(official, "automatic Paper failure result")
    goal = round_state.get("search_goal")
    if (official.digest != terminal["result_sha256"] or not isinstance(result, dict)
            or result.get("status") != "failed_mcp_unavailable"
            or not isinstance(result.get("error"), dict) or result["error"].get("code") != "failed_mcp_unavailable"
            or result.get("task_id") != state.get("task_id") or result.get("task_key") != task_key
            or result.get("attempt_id") != terminal["attempt_id"] or result.get("round_id") != round_id
            or result.get("paper_search_goal") != goal
            or result.get("input_manifest") != [{"path": item.get("path"), "sha256": item.get("sha256")}
                                               for item in terminal["selected_inputs"]]
            or any(type(result.get(field)) is not int or result[field] != 0
                   for field in ("candidate_count", "doi_present_count", "doi_missing_count"))
            or any(record.get(field) != 1 for record in (terminal, result)
                   for field in ("paper_call_ledger_version", "paper_call_capture_version"))):
        raise ValueError("automatic Paper closure result differs from its typed zero-call failure")
    receipts = terminal.get("paper_evidence_artifacts")
    if (not isinstance(receipts, list) or not receipts or receipts != result.get("evidence_manifest")
            or any(not isinstance(item, dict) or set(item) != {"path", "sha256"} for item in receipts)):
        raise ValueError("automatic Paper closure lacks its exact registered capture evidence")
    paths = [item["path"] for item in receipts]
    if (terminal.get("artifact_files") != paths
            or any(not isinstance(path, str) or not path.startswith(terminal["attempt_dir"] + "/") for path in paths)
            or len(paths) != len(set(paths))):
        raise ValueError("automatic Paper closure capture is not unique and attempt-local")
    for receipt in receipts:
        if updater.REPLY_SECURITY.read_relative(root, receipt["path"], "automatic Paper failure capture").digest != receipt["sha256"]:
            raise ValueError("automatic Paper closure capture bytes changed")
    errors: list[str] = []
    VALIDATOR._validate_stage_result(
        "paper", task_key, result, official.path, errors, new_profile=True,
        task_dir=root, expected_cutoff=state.get("prior_art_cutoff_date"),
    )
    VALIDATOR._validate_paper_call_ledger(
        root, _attempt_dir, official.path, task_key, terminal["attempt_id"], terminal, result, errors,
    )
    if errors:
        raise ValueError("automatic Paper service failure failed validation: " + errors[0])
    ledger_path = result["call_ledger"]["result_file"]
    ledger = updater.REPLY_SECURITY.parse_json(
        updater.REPLY_SECURITY.read_relative(root, ledger_path, "automatic Paper failure ledger"),
        "automatic Paper failure ledger",
    )
    if ledger.get("entries") != [] or any(type(value) is not int or value != 0 for value in result["api_calls"].values()):
        raise ValueError("automatic Paper service failure must prove zero provider calls")
    if (any(type(terminal.get(field)) is not int or terminal[field] != 0
            for field in ("provider_calls_used", "provider_calls_accounted"))
            or type(round_state.get("provider_calls_used")) is not int or round_state["provider_calls_used"] != 0):
        raise ValueError("automatic Paper service failure lost its zero-call settlement")
    for owner in (terminal, round_state):
        for field in ("provider_calls_used", "provider_calls_accounted", "provider_calls_unresolved", "attempts_used", "completed_substantive_rounds"):
            if field in owner and (type(owner[field]) is not int or owner[field] != 0):
                raise ValueError("automatic Paper service failure has nonzero or unknown accounting")
    allowance = terminal.get("provider_calls_remaining")
    if allowance is not None and (type(allowance) is not int or allowance < 0
                                  or terminal.get("role_io", {}).get("provider_calls_remaining") != allowance):
        raise ValueError("automatic Paper service failure allowance differs from its registered role IO")
    # The formal zero-ledger writer adds no unresolved balance for this
    # attempt. Other attempts' legitimate reservations remain untouched.
    updater.V7_BUDGET.unresolved_reservations(state)
    decisions = state.get("coordination", {}).get("decisions", [])
    prelaunch_decisions = [index for index, item in enumerate(decisions) if isinstance(item, dict)
                          and item.get("kind") == "end_prelaunch_execution" and item.get("task_key") == task_key
                          and item.get("attempt_id") == interrupted["attempt_id"]
                          and item.get("failure_signature") == interrupted.get("failure_signature")]
    if len(prelaunch_decisions) != 1:
        raise ValueError("automatic Paper closure lost its exact pre-launch terminalization decision")
    if any(isinstance(item, dict) and item.get("kind") == "close_paper_round" and item.get("round_id") == round_id for item in decisions):
        raise ValueError("automatic Paper service failure cannot replace an explicit source-closure receipt")
    if executor.get("mode") == "coordinator":
        reason = ending.get("reason")
        if (ending.get("evidence") != "local coordinator execution ended"
                or ending.get("failure_code") != "failed_mcp_unavailable"
                or ending.get("provider_calls_not_started") is not False
                or not isinstance(reason, str) or not reason.strip()
                or ending.get("result_file") != terminal["output_file"] or ending.get("result_sha256") != official.digest
                or terminal.get("recovery_marker") is not None
                or any(field in record for record in (terminal, executor, ending) for field in updater.RUNTIME_BINDING_FIELDS)):
            raise ValueError("automatic Paper closure local ending is inconsistent")
        path, evidence_sha = ending.get("evidence_path"), ending.get("evidence_sha256")
        if (path is None) != (evidence_sha is None):
            raise ValueError("automatic Paper closure local evidence path/hash must be paired")
        if path is not None and updater.REPLY_SECURITY.read_relative(root, path, "automatic Paper local ending evidence").digest != evidence_sha:
            raise ValueError("automatic Paper closure local evidence bytes changed")
        signature = hashlib.sha256(json.dumps({
            "failure_code": "failed_mcp_unavailable", "provider_calls_not_started": False,
            "evidence_sha256": evidence_sha, "result_sha256": official.digest,
            "reason": reason if evidence_sha is None else None,
        }, sort_keys=True).encode("utf-8")).hexdigest()
        local_decisions = [item for item in decisions if isinstance(item, dict) and item.get("kind") == "end_local_execution"
                           and item.get("task_key") == task_key and item.get("attempt_id") == terminal["attempt_id"]]
        if (len(local_decisions) != 1 or local_decisions[0].get("terminal_status") != "failed"
                or local_decisions[0].get("failure_signature") != signature
                or local_decisions[0].get("provider_calls_not_started") is not False
                or local_decisions[0].get("reason") != reason):
            raise ValueError("automatic Paper closure lacks its exact local termination decision")
        if prelaunch_decisions[0] >= next(index for index, item in enumerate(decisions) if item is local_decisions[0]):
            raise ValueError("automatic Paper closure termination precedes the pre-launch registration")
    elif executor.get("mode") == "specialist":
        marker = terminal.get("recovery_marker")
        runtime_id, generation = terminal.get("runtime_task_id"), terminal.get("runtime_generation")
        if (ending.get("evidence") != "explicit_runtime_terminalization"
                or not isinstance(runtime_id, str) or not runtime_id or type(generation) is not int or generation < 1
                or ending.get("runtime_task_id") != runtime_id or ending.get("runtime_generation") != generation
                or not isinstance(marker, dict) or marker.get("status") != "running"
                or marker.get("task_key") != task_key or marker.get("agent") != "paper"
                or marker.get("runtime_task_id") != runtime_id or marker.get("runtime_generation") != generation
                or any(marker.get(field) != terminal.get(field) for field in (
                    "attempt_id", "attempt_dir", "output_file", "input_files", "contract_version", "executor",
                ))):
            raise ValueError("automatic Paper closure native ending differs from its exact runtime binding")
        signature = hashlib.sha256(json.dumps({
            "status": "failed", "result_sha256": official.digest, "validation_rejection": None,
        }, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    else:
        raise ValueError("automatic Paper closure has no recognized execution owner")
    if terminal.get("failure_signature") != signature:
        raise ValueError("automatic Paper closure terminal failure_signature is invalid")
    loop = state.get("paper_search_loops", {}).get(goal)
    if not isinstance(loop, dict):
        raise ValueError("automatic Paper closure lost its source loop")
    if loop.get("round_id") == round_id:
        if (loop.get("status") != "failed" or loop.get("termination_reason") != "failed_mcp_unavailable"
                or loop.get("coverage_complete") is not False):
            raise ValueError("automatic Paper closure source effect must disclose failure without coverage")
    else:
        newer = state.get("paper_rounds", {}).get(loop.get("round_id"))
        if (not isinstance(newer, dict) or newer.get("source") != "paper" or newer.get("search_goal") != goal
                or newer.get("status") not in {"completed", "failed", "blocked", "abandoned"}
                or loop.get("status") not in TERMINAL_LOOP_STATUSES):
            raise ValueError("automatic Paper closure loop was replaced by unresolved source work")
    route_id = round_state.get("gap_route_id")
    if route_id is not None:
        route = state.get("gap_source_routes", {}).get(route_id)
        advances = [item for item in decisions if isinstance(item, dict) and item.get("kind") == "advance_gap_route"
                    and item.get("gap_route_id") == route_id and item.get("source") == "paper" and item.get("round_id") == round_id]
        if (not isinstance(route, dict) or route.get("source_progress", {}).get("paper") != "failed"
                or len(advances) != 1 or any(advances[0].get(field) != expected for field, expected in (
                    ("source_status", "failed"), ("task_key", task_key), ("attempt_id", terminal["attempt_id"]),
                    ("result_file", terminal["output_file"]), ("result_sha256", official.digest),
                ))):
            raise ValueError("automatic Paper closure gap transition differs from its failure receipt")
    tasks = state.get("tasks", {})
    related = {key: item for key, item in tasks.items() if isinstance(item, dict)
               and item.get("agent") in {"paper", "pscreen"} and item.get("paper_round_id", item.get("round_id")) == round_id}
    if (set(related) != {task_key} or any(item.get("status") == "running" for item in attempts)
            or any(isinstance(item, dict) and item.get("task_key") in related for item in state.get("running_tasks", []))
            or any(isinstance(item, dict) and item.get("source_round_id") == round_id
                   for item in state.get("coordination", {}).get("candidates", {}).values())
            or any(isinstance(item, dict) and (item.get("source_round_id") == round_id
                   or isinstance(item.get("source"), dict) and item["source"].get("source_round_id") == round_id)
                   for item in state.get("documents", {}).values())):
        raise ValueError("automatic Paper service failure conflicts with live or downstream source work")
    return str(round_id)


def _closed_source_recovery(
    root: Path, state: dict[str, Any], task_key: str,
    task: dict[str, Any], attempt: dict[str, Any], *, prelaunch_proven: bool,
) -> str | None:
    source = "patent" if task.get("agent") == "search" and task.get("search_source") == "patent" else "paper" if task.get("agent") == "paper" else None
    if source is None:
        return None
    round_id = attempt.get("paper_round_id", attempt.get("round_id"))
    bucket = "rounds" if source == "patent" else "paper_rounds"
    round_state = state.get(bucket, {}).get(round_id)
    if not isinstance(round_state, dict) or round_state.get("status") != "failed":
        return None
    kind = "close_round" if source == "patent" else "close_paper_round"
    decisions = state.get("coordination", {}).get("decisions", [])
    matches = [item for item in decisions if isinstance(item, dict)
               and item.get("kind") == kind and item.get("round_id") == round_id
               and item.get("source_status") == "failed"
               and isinstance(item.get("terminal_receipt"), dict)
               and item["terminal_receipt"].get("task_key") == task_key]
    if len(matches) != 1:
        raise ValueError("interrupted source lacks one exact checked source-closure decision")
    receipt = matches[0]["terminal_receipt"]
    if receipt.get("attempt_id") != attempt.get("attempt_id") and not prelaunch_proven:
        return None
    if prelaunch_proven:
        updater = VALIDATOR.STATE_UPDATER
        old_id = updater.ATTEMPT_ID_RE.fullmatch(attempt.get("attempt_id", ""))
        receipt_id = receipt.get("attempt_id")
        terminal_id = updater.ATTEMPT_ID_RE.fullmatch(receipt_id) if isinstance(receipt_id, str) else None
        attempts = task.get("attempts", [])
        positions = [index for index, item in enumerate(attempts)
                     if isinstance(item, dict) and item.get("attempt_id") in {attempt.get("attempt_id"), receipt_id}]
        if (old_id is None or terminal_id is None or int(terminal_id.group(1)) < int(old_id.group(1))
                or (receipt_id != attempt.get("attempt_id") and (
                    len(positions) != 2 or attempts[positions[0]].get("attempt_id") != attempt.get("attempt_id")
                ))):
            raise ValueError("checked source closure must follow the interrupted pre-launch registration")
    # An earlier no-invocation registration may be resolved by a later checked
    # failure closure of this same source task; the terminal receipt still
    # identifies the actual latest attempt and is never rewritten to the old ID.
    VALIDATOR.GAP.validate_no_output_source_terminal(root, state, source, round_id, receipt, closed_round=True)
    return str(round_id)


def _resolved_interruption(
    root: Path, state: dict[str, Any], task_key: str,
    task: dict[str, Any], attempt: dict[str, Any], audit: _Audit, *, base_valid: bool,
) -> bool:
    if not base_valid or state.get("contract_version") != 7 or attempt.get("contract_version") != 7:
        return False
    try:
        prelaunch = attempt.get("prelaunch_failure") is not None
        if prelaunch:
            VALIDATOR.STATE_UPDATER.validate_prelaunch_v7_failure_proof(
                root / "workflow_state.json", state, task_key, task, attempt,
            )
            successor = _successful_recovery_successor(root, state, task_key, task, attempt)
            if successor is not None:
                audit.passed("RECOVERY_HISTORY", f"{task_key}/{attempt['attempt_id']}: checked pre-launch history resolved by selected {successor}")
                return True
            automatic_round = _automatic_paper_failure_recovery(root, state, task_key, task, attempt)
            if automatic_round is not None:
                audit.passed("RECOVERY_HISTORY", f"{task_key}/{attempt['attempt_id']}: checked pre-launch history resolved by typed Paper failure {automatic_round}")
                return True
        closed_round = _closed_source_recovery(root, state, task_key, task, attempt, prelaunch_proven=prelaunch)
        if closed_round is not None:
            audit.passed("RECOVERY_HISTORY", f"{task_key}/{attempt['attempt_id']}: checked interruption resolved by source closure {closed_round}")
            return True
    except (ValueError, OSError, UnicodeError) as exc:
        audit.failed("RECOVERY_HISTORY", str(exc), f"workflow_state.json/tasks/{task_key}/attempts")
    return False


def _check_state_quiescence(
    root: Path, state: Mapping[str, Any], audit: _Audit, *, base_valid: bool,
) -> None:
    if state.get("schema_version") != 3 or state.get("contract_version") not in {6, 7}:
        audit.failed("CASE_SCHEMA", "case completion requires schema_version=3 and contract_version=6 or 7", "workflow_state.json")
    else:
        audit.passed("CASE_SCHEMA", "workflow state uses schema 3 / contract 6")
    profile = state.get("validation_contract")
    if not isinstance(profile, dict) or not isinstance(profile.get("schema_revision"), str) or not profile.get("schema_revision") or not isinstance(profile.get("build"), str) or not profile.get("build"):
        audit.failed("CASE_PROFILE", "new case completion requires a non-empty validation_contract schema_revision and build", "workflow_state.json/validation_contract")
    else:
        audit.passed("CASE_PROFILE", "validation contract profile is explicit")
    # ``phase`` is a human-facing overview only.  It is deliberately not a
    # completion gate: workflow-state.md defines quiescence from the selected
    # task chain, source loops, running tasks, and barriers.  Keep the value in
    # the receipt for diagnosis without allowing a stale overview to hide a
    # completed chain (or an active one).
    audit.passed("CASE_PHASE", f"case phase {state.get('phase')!r} is informational only")
    if state.get("search_work_pending") is not False:
        audit.failed("SEARCH_WORK_PENDING", "search_work_pending must be false at final acceptance", "workflow_state.json/search_work_pending")
    else:
        audit.passed("SEARCH_WORK_PENDING", "no search work remains pending")

    running = state.get("running_tasks")
    if not isinstance(running, list):
        audit.failed("RUNNING_TASKS", "running_tasks must be an array", "workflow_state.json/running_tasks")
    elif running:
        audit.failed("RUNNING_TASKS", f"running_tasks must be empty at final acceptance (found {len(running)})", "workflow_state.json/running_tasks")
    else:
        audit.passed("RUNNING_TASKS", "running_tasks is empty")

    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        audit.failed("TASKS", "tasks must be an object", "workflow_state.json/tasks")
        return
    active: list[str] = []
    for task_key, task in tasks.items():
        if not isinstance(task, dict):
            audit.failed("TASKS", f"task {task_key!r} must be an object", f"workflow_state.json/tasks/{task_key}")
            continue
        attempts = task.get("attempts")
        if not isinstance(attempts, list):
            if task.get("status") in ACTIVE_STATUSES:
                active.append(f"{task_key}:task={task.get('status')}")
            continue
        interruptions = [item for item in attempts if isinstance(item, dict) and item.get("status") == "interrupted"]
        resolved = {item.get("attempt_id") for item in interruptions
                    if _resolved_interruption(root, dict(state), task_key, task, item, audit, base_valid=base_valid)}
        if task.get("status") in ACTIVE_STATUSES and not (
            task.get("status") == "interrupted" and interruptions
            and all(item.get("attempt_id") in resolved for item in interruptions)
        ):
            active.append(f"{task_key}:task={task.get('status')}")
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            status = attempt.get("status")
            if status == "interrupted" and attempt.get("attempt_id") in resolved:
                continue
            if status in ACTIVE_STATUSES or status == "interrupted":
                active.append(f"{task_key}/{attempt.get('attempt_id')}:attempt={status}")
        selected = task.get("selected_attempt")
        if selected is not None:
            match = next((item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == selected), None)
            if not isinstance(match, dict) or match.get("status") not in TERMINAL_ATTEMPT_STATUSES:
                active.append(f"{task_key}/{selected}:selected-not-terminal")
    if active:
        audit.failed("TASK_ACTIVE", "required work is still active: " + ", ".join(active), "workflow_state.json/tasks")
    else:
        audit.passed("TASK_ACTIVE", "all registered tasks and attempts are terminal or disclosed failure history")

    priority = state.get("search_source_priority")
    if not isinstance(priority, dict) or priority.get("status") != "resolved":
        audit.failed("SOURCE_PRIORITY", "search_source_priority must be resolved at final acceptance", "workflow_state.json/search_source_priority")
    else:
        audit.passed("SOURCE_PRIORITY", "search source priority is resolved")
    _check_terminal_containers(state, audit, base_valid=base_valid)
    _check_registered_retrieval_work(state, audit)
    _check_barriers(state, audit)


def _check_terminal_containers(
    state: Mapping[str, Any], audit: _Audit, *, base_valid: bool,
) -> None:
    containers = ("search_loops", "paper_search_loops", "web_search_loops")
    bad: list[str] = []
    for container_name in containers:
        container = state.get(container_name)
        if not isinstance(container, Mapping):
            audit.failed("SOURCE_LOOPS", f"{container_name} must be an object", f"workflow_state.json/{container_name}")
            continue
        for goal, loop in container.items():
            if not isinstance(loop, Mapping):
                bad.append(f"{container_name}.{goal}:not-object")
                continue
            status = loop.get("status")
            if status in ACTIVE_STATUSES or status not in TERMINAL_LOOP_STATUSES:
                bad.append(f"{container_name}.{goal}={status!r}")
    rounds = state.get("web_search_rounds")
    if not isinstance(rounds, Mapping):
        audit.failed("SOURCE_LOOPS", "web_search_rounds must be an object for contract 6", "workflow_state.json/web_search_rounds")
    else:
        for round_id, round_state in rounds.items():
            if not isinstance(round_state, Mapping) or round_state.get("status") in ACTIVE_STATUSES:
                bad.append(f"web_search_rounds.{round_id}={round_state.get('status') if isinstance(round_state, Mapping) else 'not-object'!r}")
    routes = state.get("gap_source_routes")
    if not isinstance(routes, Mapping):
        audit.failed("SOURCE_ROUTES", "gap_source_routes must be an object", "workflow_state.json/gap_source_routes")
    else:
        for route_id, route in routes.items():
            if not isinstance(route, Mapping):
                bad.append(f"gap_source_routes.{route_id}:not-object")
                continue
            status = route.get("status")
            if status == "superseded" and state.get("contract_version", 0) >= 7 and base_valid:
                # The base validator has already checked the paired decision,
                # immutable archive receipts, and successor's full target set.
                # Retired source progress remains an audit snapshot, not work.
                continue
            if status in ACTIVE_STATUSES or status not in {"resolved", "completed"}:
                bad.append(f"gap_source_routes.{route_id}={status!r}")
            progress = route.get("source_progress")
            if not isinstance(progress, Mapping):
                bad.append(f"gap_source_routes.{route_id}.source_progress:not-object")
            else:
                for source, source_status in progress.items():
                    if source_status in ACTIVE_STATUSES or source_status not in TERMINAL_LOOP_STATUSES:
                        bad.append(f"gap_source_routes.{route_id}.{source}={source_status!r}")
    if bad:
        audit.failed("SOURCE_LOOPS", "source loop/route work is not terminal: " + ", ".join(bad), "workflow_state.json")
    else:
        audit.passed("SOURCE_LOOPS", "all source loops, rounds, and gap routes are terminal")


def _check_registered_retrieval_work(state: Mapping[str, Any], audit: _Audit) -> None:
    """Reject open round/document work that is outside the task list.

    The workflow state keeps round and per-document progress separately from
    agent tasks.  The base validator checks their shape and provenance, but a
    final acceptance must also reject an active stage when its task happens to
    look terminal.  ``not_started`` remains valid for optional document
    work; an acquired fulltext, however, must have a terminal compare status.
    """
    bad: list[str] = []

    for container_name in ("rounds", "paper_rounds"):
        container = state.get(container_name)
        if container is None:
            continue
        if not isinstance(container, Mapping):
            bad.append(f"{container_name}:not-object")
            continue
        for round_id, round_state in container.items():
            if not isinstance(round_state, Mapping):
                bad.append(f"{container_name}.{round_id}:not-object")
                continue
            status = round_state.get("status")
            if status not in ROUND_TERMINAL_STATUSES:
                bad.append(f"{container_name}.{round_id}={status!r}")

    documents = state.get("documents")
    if documents is not None:
        if not isinstance(documents, Mapping):
            bad.append("documents:not-object")
        else:
            for doc_id, document in documents.items():
                if not isinstance(document, Mapping):
                    bad.append(f"documents.{doc_id}:not-object")
                    continue
                f_status = document.get("f_status")
                a_status = document.get("a_status")
                if f_status is not None and f_status != "not_started" and f_status not in DOCUMENT_F_TERMINAL_STATUSES:
                    bad.append(f"documents.{doc_id}.f_status={f_status!r}")
                if a_status is not None and a_status != "not_started" and a_status not in DOCUMENT_A_TERMINAL_STATUSES:
                    bad.append(f"documents.{doc_id}.a_status={a_status!r}")
                if f_status in {"success", "partial"} and a_status not in DOCUMENT_A_TERMINAL_STATUSES:
                    bad.append(f"documents.{doc_id}:fulltext acquired without terminal compare")

    if bad:
        audit.failed(
            "RETRIEVAL_WORK",
            "round/document work is not terminal: " + ", ".join(bad),
            "workflow_state.json",
        )
    else:
        audit.passed("RETRIEVAL_WORK", "all registered rounds and document work are terminal or optional")


def _check_barriers(state: Mapping[str, Any], audit: _Audit) -> None:
    barriers = state.get("barriers")
    if barriers is None:
        audit.failed("BARRIERS", "barriers must be present and closed at final acceptance", "workflow_state.json/barriers")
        return
    if not isinstance(barriers, Mapping):
        audit.failed("BARRIERS", "barriers must be an object", "workflow_state.json/barriers")
        return
    open_barriers: list[str] = []
    for name, value in barriers.items():
        if name == "capability_unavailable":
            if isinstance(value, Mapping) and value:
                open_barriers.append(f"{name} has {len(value)} checkpoint(s)")
            elif value not in ({}, None):
                open_barriers.append(f"{name} is malformed")
            continue
        if isinstance(value, Mapping):
            status = value.get("status")
            if status is None:
                if value:
                    open_barriers.append(f"{name} has no terminal status")
            elif status not in TERMINAL_BARRIER_STATUSES:
                open_barriers.append(f"{name}={status!r}")
        elif isinstance(value, list):
            if value:
                open_barriers.append(f"{name} has {len(value)} item(s)")
        elif value not in (None, False):
            open_barriers.append(f"{name}={value!r}")
    if open_barriers:
        audit.failed("BARRIERS", "open barriers remain: " + ", ".join(open_barriers), "workflow_state.json/barriers")
    else:
        audit.passed("BARRIERS", "all workflow barriers are closed")


def _check_target(root: Path, state: Mapping[str, Any], audit: _Audit) -> tuple[dict[str, Any] | None, Path | None, dict[str, Any] | None]:
    target_check_start = len(audit.checks)
    target = state.get("target_patent")
    if not isinstance(target, Mapping):
        audit.failed("TARGET_SELECTION", "target_patent selected Fetch pointer is required", "workflow_state.json/target_patent")
        return None, None, None
    selected = target.get("selected_f_attempt")
    result_file = target.get("selected_result_file") or target.get("result_file")
    fulltext_file = target.get("selected_fulltext_file") or target.get("fulltext_file")
    task_key = target.get("task_key") or "target_patent"
    if task_key not in {"target_patent", "fetch:target"}:
        audit.failed("TARGET_SELECTION", "target_patent.task_key is invalid", "workflow_state.json/target_patent/task_key")
        return None, None, None
    if target.get("status") not in TARGET_PROJECTION_TERMINAL_STATUSES:
        audit.failed("TARGET_SELECTION", "target_patent status must be terminal", "workflow_state.json/target_patent/status")
    # The target pointer is only a projection.  Require the canonical task
    # record and let the shared task/attempt checker verify unique selection,
    # terminal attempt status, result identity, and the registered result hash.
    task, attempt, result_path, result = _task_attempt(
        root,
        state,
        task_key,
        audit,
        required_agent="fetch",
    )
    if not isinstance(task, dict) or not isinstance(attempt, dict):
        return result, None, task if isinstance(task, dict) else None
    if task.get("status") not in TERMINAL_ATTEMPT_STATUSES:
        audit.failed(
            "TASK_SELECTION",
            f"target Fetch task {task_key!r} must be terminal",
            f"workflow_state.json/tasks/{task_key}/status",
        )
    if task.get("selected_attempt") != selected:
        audit.failed(
            "TARGET_SELECTION",
            "target task selected_attempt does not match target_patent.selected_f_attempt",
            f"workflow_state.json/tasks/{task_key}/selected_attempt",
        )
    if attempt.get("output_file") != result_file:
        audit.failed(
            "TARGET_POINTER",
            "target task output_file does not match target_patent result_file",
            f"workflow_state.json/tasks/{task_key}/attempts",
        )
    pointer_result_path = _safe_path(root, result_file, audit, "TARGET_POINTER", "selected target Fetch result")
    if result_path is not None and pointer_result_path is not None:
        try:
            if result_path.resolve() != pointer_result_path.resolve():
                audit.failed("TARGET_POINTER", "selected target result path differs from registered task output", pointer_result_path)
        except OSError as exc:
            audit.failed("TARGET_POINTER", f"selected target result path cannot be resolved ({exc})", pointer_result_path)
    fulltext_path = _safe_path(root, fulltext_file, audit, "TARGET_POINTER", "selected target Fetch fulltext")
    if not isinstance(selected, str) or not selected:
        audit.failed("TARGET_SELECTION", "target_patent.selected_f_attempt is required", "workflow_state.json/target_patent/selected_f_attempt")
    if not isinstance(result, dict):
        return None, fulltext_path, None
    if result.get("task_key") not in {"target_patent", "fetch:target"} or result.get("mode") != "target_patent" or result.get("status") != "success":
        audit.failed("TARGET_RESULT", "selected target Fetch must be a successful target_patent result", result_path)
    if result.get("attempt_id") != selected:
        audit.failed("TARGET_SELECTION", "selected target Fetch attempt does not match target_patent.selected_f_attempt", result_path)
    if result.get("file_path") != fulltext_file:
        audit.failed("TARGET_POINTER", "target_patent fulltext pointer does not match selected Fetch file_path", result_path)
    if fulltext_path is None or not fulltext_path.is_file():
        if fulltext_path is not None:
            audit.failed("TARGET_POINTER", "selected target Fetch fulltext is missing", fulltext_path)
    elif result_path is not None:
        try:
            fulltext_path.resolve().relative_to(result_path.parent.resolve())
        except ValueError:
            audit.failed("TARGET_POINTER", "selected target Fetch fulltext must stay in its Fetch attempt", fulltext_path)
    if isinstance(target.get("selected_result_sha256"), str) and result_path is not None and target["selected_result_sha256"] != _sha256(result_path):
        audit.failed("TARGET_HASH", "target_patent selected_result_sha256 does not match result bytes", "workflow_state.json/target_patent")
    if isinstance(target.get("selected_fulltext_sha256"), str) and fulltext_path is not None and fulltext_path.is_file() and target["selected_fulltext_sha256"] != _sha256(fulltext_path):
        audit.failed("TARGET_HASH", "target_patent selected_fulltext_sha256 does not match fulltext bytes", "workflow_state.json/target_patent")
    task_info_path = root / "task_info.json"
    if task_info_path.is_file() and isinstance(result_path, Path) and isinstance(fulltext_file, str):
        task_info = VALIDATOR.load_json(task_info_path, [])
        target_fetch = task_info.get("target_fetch") if isinstance(task_info, Mapping) else None
        if isinstance(target_fetch, Mapping):
            expected = {
                "task_key": task_key,
                "attempt_id": selected,
                "result_file": result_file,
                "fulltext_file": fulltext_file,
            }
            mismatches = [field for field, value in expected.items() if target_fetch.get(field) != value]
            if mismatches:
                audit.failed("TARGET_INFO_POINTER", "task_info.target_fetch disagrees with selected target pointer: " + ", ".join(mismatches), task_info_path)
            claims_source = task_info.get("claims_source")
            if isinstance(claims_source, Mapping) and claims_source.get("fulltext_file") != fulltext_file:
                audit.failed("TARGET_INFO_POINTER", "task_info.claims_source.fulltext_file does not match selected target fulltext", task_info_path)
    target_failed = any(item.get("status") == "failed" for item in audit.checks[target_check_start:])
    if isinstance(result, dict) and not target_failed:
        audit.passed("TARGET_SELECTION", "selected target Fetch task, attempt, identity, pointers, and hashes are bound")
    return result, fulltext_path, task


def _check_feature(root: Path, state: Mapping[str, Any], audit: _Audit) -> tuple[dict[str, Any] | None, Path | None]:
    tasks = state.get("tasks")
    candidates: list[tuple[str, dict[str, Any]]] = []
    if isinstance(tasks, Mapping):
        for task_key, task in tasks.items():
            if isinstance(task_key, str) and isinstance(task, dict) and task.get("agent") == "feature" and task.get("reply_round_id") is None and not task_key.startswith("reply-") and task.get("selected_attempt") is not None:
                candidates.append((task_key, task))
    if len(candidates) != 1:
        audit.failed("FEATURE_SELECTION", f"exactly one selected root Feature is required (found {len(candidates)})", "workflow_state.json/tasks")
        return None, None
    task_key, task = candidates[0]
    _task, attempt, path, result = _task_attempt(root, state, task_key, audit, required_agent="feature")
    if not isinstance(result, dict) or path is None or not isinstance(attempt, dict):
        return result, path
    if result.get("retrieval_contract_version") != 3 or result.get("feature_scope") != "claim_only":
        audit.failed("FEATURE_CONTRACT", "selected Feature must be retrieval_contract_version=3 and feature_scope=claim_only", path)
    else:
        audit.passed("FEATURE_CONTRACT", "selected Feature is claim-only v3")
    return result, path


def _check_judge(root: Path, state: Mapping[str, Any], feature: Mapping[str, Any] | None, feature_path: Path | None, audit: _Audit) -> tuple[dict[str, Any] | None, Path | None]:
    tasks = state.get("tasks")
    candidates: list[tuple[str, dict[str, Any]]] = []
    if isinstance(tasks, Mapping):
        for task_key, task in tasks.items():
            if isinstance(task_key, str) and isinstance(task, dict) and task.get("agent") == "judge" and task.get("reply_round_id") is None and not task_key.startswith("reply-") and task.get("selected_attempt") is not None:
                candidates.append((task_key, task))
    if len(candidates) != 1:
        audit.failed("JUDGE_SELECTION", f"exactly one selected root Judge is required (found {len(candidates)})", "workflow_state.json/tasks")
        return None, None
    task_key, _task = candidates[0]
    _task, attempt, path, result = _task_attempt(root, state, task_key, audit, required_agent="judge")
    if isinstance(result, dict) and path is not None and isinstance(attempt, dict):
        if feature_path is not None:
            feature_rel = _relative(feature_path, root)
            if result.get("feature_result_file") != feature_rel:
                audit.failed("JUDGE_POINTER", "Judge feature_result_file does not match selected Feature path", path)
            elif isinstance(result.get("feature_result_sha256"), str) and result["feature_result_sha256"] != _sha256(feature_path):
                audit.failed("JUDGE_HASH", "Judge feature_result_sha256 does not match selected Feature bytes", path)
        audit.passed("JUDGE_SELECTION", "selected Judge is terminal and identity/hash bound")
    return result, path


def _manifest_entries(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    value = payload.get("selected_evidence_manifest", payload.get("evidence_manifest"))
    if isinstance(value, Mapping):
        return [entry for entry in value.values() if isinstance(entry, Mapping)]
    return [entry for entry in value if isinstance(entry, Mapping)] if isinstance(value, list) else []


def _check_report(root: Path, state: Mapping[str, Any], judge_path: Path | None, judge: Mapping[str, Any] | None, audit: _Audit) -> None:
    tasks = state.get("tasks")
    task = tasks.get("report") if isinstance(tasks, Mapping) else None
    if not isinstance(task, dict) or task.get("agent") != "report" or task.get("selected_attempt") is None:
        audit.failed("REPORT_SELECTION", "task_key=report must have one selected report attempt", "workflow_state.json/tasks/report")
        return
    selected = task.get("selected_attempt")
    attempts = task.get("attempts")
    matches = [item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == selected] if isinstance(attempts, list) else []
    if len(matches) != 1:
        audit.failed("REPORT_SELECTION", "selected report attempt must be unique", "workflow_state.json/tasks/report/selected_attempt")
        return
    attempt = matches[0]
    if attempt.get("status") not in TERMINAL_ATTEMPT_STATUSES:
        audit.failed("REPORT_ATTEMPT_ACTIVE", "selected report attempt is not terminal", "workflow_state.json/tasks/report")
    output_path = _safe_path(root, attempt.get("output_file"), audit, "REPORT_POINTER", "selected report draft")
    attempt_dir = _safe_path(root, attempt.get("attempt_dir"), audit, "REPORT_POINTER", "selected report attempt_dir")
    if output_path is None or attempt_dir is None:
        return
    try:
        output_path.resolve().relative_to(attempt_dir.resolve())
    except ValueError:
        audit.failed("REPORT_POINTER", "report draft must remain inside its attempt directory", output_path)
    if output_path.name != "report.md":
        audit.failed("REPORT_POINTER", "selected report output_file must be report.md inside the attempt", output_path)
    if not output_path.is_file():
        audit.failed("REPORT_POINTER", "selected report draft is missing", output_path)
        return
    manifest_path = output_path.with_name("report.json")
    if not manifest_path.is_file():
        audit.failed("REPORT_MANIFEST", "selected report attempt-local report.json is missing", manifest_path)
        return
    artifact_files = attempt.get("artifact_files")
    manifest_rel = _relative(manifest_path, root)
    if not isinstance(artifact_files, list) or artifact_files.count(manifest_rel) != 1:
        audit.failed("REPORT_MANIFEST", "selected report attempt must register report.json exactly once in artifact_files", "workflow_state.json/tasks/report/attempts")
    root_report = root / "report.md"
    root_manifest = root / "report.json"
    if not root_report.is_file() or root_report.read_bytes() != output_path.read_bytes():
        audit.failed("REPORT_PUBLICATION", "root report.md does not equal the selected attempt-local report.md", root_report)
    if not root_manifest.is_file() or root_manifest.read_bytes() != manifest_path.read_bytes():
        audit.failed("REPORT_PUBLICATION", "root report.json does not equal the selected attempt-local report.json", root_manifest)
    if attempt.get("delivery_file") != "report.md":
        audit.failed("REPORT_POINTER", "selected report delivery_file must be report.md", "workflow_state.json/tasks/report/delivery_file")
    _check_result_hash(attempt, output_path, audit, "selected report draft")
    errors: list[str] = []
    VALIDATOR.validate_report_markdown(output_path, errors, state=dict(state), task_dir=root, strict=True)
    if errors:
        for message in errors:
            audit.failed("REPORT_STRICT", message, output_path)
    else:
        audit.passed("REPORT_STRICT", "selected report passes strict Markdown and manifest validation")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return
    if not isinstance(manifest, dict):
        return
    selected_judge = manifest.get("selected_judge")
    if judge_path is not None and isinstance(selected_judge, Mapping):
        judge_rel = _relative(judge_path, root)
        judge_sha = _sha256(judge_path)
        if selected_judge.get("path") != judge_rel:
            audit.failed("REPORT_JUDGE_POINTER", "report selected_judge.path does not match state selected Judge output", manifest_path)
        if selected_judge.get("sha256") != judge_sha:
            audit.failed("REPORT_JUDGE_HASH", "report selected_judge.sha256 does not match state selected Judge bytes", manifest_path)
    summary = manifest.get("judge_summary")
    if isinstance(summary, Mapping) and isinstance(judge, Mapping):
        for field in ("claims_allowable", "rejection_type", "novelty_conclusion", "inventive_step_conclusion"):
            if summary.get(field) != judge.get(field):
                audit.failed("REPORT_JUDGE_SUMMARY", f"report judge_summary.{field} disagrees with selected Judge", manifest_path)
    entries = _manifest_entries(manifest)
    if judge_path is not None:
        judge_entry = {_entry.get("path"): _entry.get("sha256") for _entry in entries}
        judge_rel = _relative(judge_path, root)
        if judge_rel not in judge_entry or judge_entry[judge_rel] != _sha256(judge_path):
            audit.failed("REPORT_EVIDENCE_POINTER", "selected evidence manifest must include the selected Judge path and matching SHA", manifest_path)


def verify_case_completion(task_dir: Path, *, include_receipt: bool = False) -> dict[str, Any]:
    """Verify one absolute task directory without mutating any case file."""
    root = Path(task_dir)
    if not root.is_absolute():
        return {"schema_version": RESULT_SCHEMA, "task": str(root), "valid": False, "checks": [], "errors": [{"code": "TASK_PATH", "message": "--task must be an absolute path"}], "warnings": []}
    root = root.resolve()
    audit = _Audit(root)
    state_path = root / "workflow_state.json"
    state: dict[str, Any] | None = None
    if not root.is_dir():
        audit.failed("TASK_PATH", "task path is not a directory", root)
    elif not state_path.is_file():
        audit.failed("STATE", "workflow_state.json is missing", state_path)
    else:
        errors: list[str] = []
        loaded = VALIDATOR.load_json(state_path, errors)
        if isinstance(loaded, dict):
            state = loaded
        else:
            audit.failed("STATE", "workflow_state.json is unreadable" + (f" ({errors[0]})" if errors else ""), state_path)

    base_receipt: dict[str, Any] = {
        "schema_version": VALIDATOR.VALIDATION_RECEIPT_SCHEMA,
        "valid": False,
        "hard": [],
        "warnings": [],
        "notes": [],
        "diagnostics": [],
    }
    if state is not None:
        base_receipt = VALIDATOR.validate_task_workspace_diagnostics(root)
        for issue in base_receipt.get("hard", []):
            if isinstance(issue, Mapping):
                audit.failed("BASE_VALIDATOR", str(issue.get("message", "workflow validator rejected the task")), "workflow_state.json")
        if state.get("contract_version") == 7:
            # Share the coordinator's exact obligation semantics, including
            # explicit Fetch/Compare requests that an explanation cannot fulfill.
            pending = VALIDATOR.GAP.V7.readiness(state).get("required_obligations", [])
            if pending:
                audit.failed("REQUIRED_OBLIGATIONS", "required work remains: " + ", ".join(pending), state_path)
            else:
                audit.passed("REQUIRED_OBLIGATIONS", "all required coordinator obligations are fulfilled or withdrawn")
        _check_state_quiescence(root, state, audit, base_valid=not bool(base_receipt.get("hard")))
        _check_target(root, state, audit)
        feature, feature_path = _check_feature(root, state, audit)
        judge, judge_path = _check_judge(root, state, feature, feature_path, audit)
        _check_report(root, state, judge_path, judge, audit)

    receipt = {
        "schema_version": RECEIPT_SCHEMA,
        "validator": {
            "name": "verify_case_completion",
            "build": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        },
        "task": str(root),
        "valid": not audit.errors,
        "checks": audit.checks,
        "errors": audit.errors,
        "warnings": base_receipt.get("warnings", []),
        "base_validator": base_receipt,
    }
    result: dict[str, Any] = {
        "schema_version": RESULT_SCHEMA,
        "task": str(root),
        "valid": receipt["valid"],
        "checks": audit.checks,
        "errors": audit.errors,
        "warnings": receipt["warnings"],
    }
    if include_receipt:
        result["receipt"] = receipt
    return result


def _write_receipt(path: Path, receipt: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only final acceptance for one contract-6 or contract-7 patent case")
    parser.add_argument("--task", type=Path, required=True, help="absolute task workspace")
    parser.add_argument("--json", action="store_true", help="print one machine-readable result")
    parser.add_argument(
        "--receipt",
        nargs="?",
        const=Path("-"),
        type=Path,
        help="explicitly include the receipt, or write it to this path",
    )
    args = parser.parse_args(argv)
    if not args.task.is_absolute():
        result = {"schema_version": RESULT_SCHEMA, "task": str(args.task), "valid": False, "checks": [], "errors": [{"code": "TASK_PATH", "message": "--task must be an absolute path"}], "warnings": []}
    else:
        result = verify_case_completion(args.task, include_receipt=args.receipt is not None)
    receipt_stdout = args.receipt is not None and str(args.receipt) == "-"
    if args.receipt is not None and not receipt_stdout:
        receipt = result.get("receipt")
        if not isinstance(receipt, Mapping):
            receipt = {"schema_version": RECEIPT_SCHEMA, "task": result.get("task"), "valid": False, "errors": result.get("errors", []), "checks": result.get("checks", [])}
        _write_receipt(args.receipt, receipt)
    if args.json or receipt_stdout:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        print("case completion: " + ("OK" if result.get("valid") else "REJECTED"))
        for error in result.get("errors", []):
            print(f"ERROR: {error.get('code')}: {error.get('message')}")
    return 0 if result.get("valid") else 1


if __name__ == "__main__":
    sys.exit(main())
