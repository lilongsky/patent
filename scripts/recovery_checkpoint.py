#!/usr/bin/env python3
"""Read the immutable workflow checkpoint used by coordinator recovery.

This entry point is intentionally read-only.  It is run before a coordinator
continues a case, changes model, or handles a stage failure.  The returned
decision is derived from the case root and its ``workflow_state.json``; no
attempt, marker, archive, or state bytes are created or changed here.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any


_SECURITY_SPEC = importlib.util.spec_from_file_location(
    "recovery_checkpoint_security",
    Path(__file__).resolve().with_name("reply_security.py"),
)
assert _SECURITY_SPEC and _SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(_SECURITY_SPEC)
_SECURITY_SPEC.loader.exec_module(SECURITY)
_STATE_SPEC = importlib.util.spec_from_file_location("recovery_checkpoint_state", Path(__file__).with_name("update_workflow_state.py"))
assert _STATE_SPEC and _STATE_SPEC.loader
STATE = importlib.util.module_from_spec(_STATE_SPEC)
_STATE_SPEC.loader.exec_module(STATE)


PUBLICATION_RE = re.compile(r"^CN\d+A$")
ATTEMPT_ID_RE = re.compile(r"^attempt_\d{3}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
EXECUTION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
TRIGGERS = {"continue", "model-change", "stage-failure"}
DRAFT_NAME = "result.preflight.json"
TRACKING_NAME = "result.preflight.state.json"


class RecoveryError(ValueError):
    """The root or state cannot be safely interpreted as a checkpoint."""


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(str(path)))


def _archive_root(root: Path) -> Path:
    # The hand-maintenance restart helper stores archives beside case roots in
    # the workspace-level .history directory.
    return root.parent / ".history" / root.name


def _archived_runs(root: Path) -> list[str]:
    archive = _archive_root(root)
    if archive.is_symlink():
        raise RecoveryError("workspace history must not be a symlink")
    if not archive.is_dir():
        return []
    runs: list[str] = []
    for child in archive.iterdir():
        if child.is_symlink():
            continue
        if child.is_dir() and re.fullmatch(r"run_[0-9]{3}", child.name):
            runs.append(child.name)
    return sorted(runs)


def _read_state(path: Path) -> dict[str, Any]:
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise RecoveryError("workflow_state.json is missing") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise RecoveryError("workflow_state.json must be a unique regular file")
    try:
        payload, _mode = STATE.read_state_readonly(path)
        value = json.loads(payload.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RecoveryError(f"workflow_state.json is unreadable: {exc}") from exc
    if not isinstance(value, dict):
        raise RecoveryError("workflow_state.json must be a JSON object")
    revision = value.get("revision")
    if type(revision) is not int or revision < 0:
        raise RecoveryError("workflow_state.revision must be a non-negative integer")
    return value


def _selected_pointers(state: dict[str, Any]) -> list[str]:
    """Return selected task/pointer locations without choosing a result."""
    locations: list[str] = []
    tasks = state.get("tasks")
    if isinstance(tasks, dict):
        for task_key in sorted(tasks):
            task = tasks[task_key]
            if isinstance(task, dict) and task.get("selected_attempt") is not None:
                locations.append(f"/tasks/{task_key}/selected_attempt")

    def visit(value: object, pointer: str) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                child_pointer = f"{pointer}/{key}" if pointer else f"/{key}"
                if key.startswith("selected_") and child not in (None, "", [], {}):
                    # The task-level selected_attempt was already recorded;
                    # keep all other selected pointers as recovery evidence.
                    if child_pointer not in locations:
                        locations.append(child_pointer)
                visit(child, child_pointer)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f"{pointer}/{index}")

    visit(state, "")
    return sorted(locations)


def _running_markers(state: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    tasks = state.get("tasks")
    running = state.get("running_tasks")
    if not isinstance(tasks, dict) or not isinstance(running, list):
        return [], "tasks and running_tasks must be present"
    markers: list[dict[str, Any]] = []
    for index, marker in enumerate(running):
        if not isinstance(marker, dict):
            return [], f"running_tasks[{index}] must be an object"
        task_key = marker.get("task_key")
        attempt_id = marker.get("attempt_id")
        if not isinstance(task_key, str) or not isinstance(attempt_id, str):
            return [], f"running_tasks[{index}] lacks task_key/attempt_id"
        if marker.get("status") != "running":
            return [], f"running_tasks[{index}] is not running"
        task = tasks.get(task_key)
        if not isinstance(task, dict) or task.get("status") != "running" or task.get("selected_attempt") is not None:
            return [], f"running_tasks[{index}] does not bind a running unselected task"
        attempts = task.get("attempts")
        if not isinstance(attempts, list):
            return [], f"tasks.{task_key}.attempts must be an array"
        matches = [item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id]
        if len(matches) != 1 or matches[0].get("status") != "running":
            return [], f"running_tasks[{index}] does not bind one running attempt"
        attempt = matches[0]
        for field in ("agent", "attempt_dir", "output_file", "input_files"):
            expected = task.get("agent") if field == "agent" else attempt.get(field)
            if marker.get(field) != expected:
                return [], f"running_tasks[{index}] {field} does not match its attempt"
        for field in ("runtime_task_id", "runtime_generation"):
            if field in attempt or field in marker:
                if field not in attempt or field not in marker or attempt.get(field) != marker.get(field):
                    return [], f"running_tasks[{index}] {field} does not match its attempt"
        if attempt.get("contract_version") == 7:
            executor = attempt.get("executor")
            if (
                marker.get("contract_version") != 7
                or not isinstance(executor, dict)
                or executor.get("mode") not in {"specialist", "coordinator"}
                or not isinstance(executor.get("execution_id"), str)
                or EXECUTION_ID_RE.fullmatch(executor["execution_id"]) is None
                or marker.get("executor") != executor
            ):
                return [], f"running_tasks[{index}] v7 executor identity does not match its attempt"
            attempt_runtime_fields = {
                field for field in ("runtime_task_id", "runtime_generation") if field in attempt
            }
            marker_runtime_fields = {
                field for field in ("runtime_task_id", "runtime_generation") if field in marker
            }
            if attempt_runtime_fields != marker_runtime_fields or len(attempt_runtime_fields) == 1:
                return [], f"running_tasks[{index}] has an incomplete v7 runtime binding"
            runtime = _runtime_pair(attempt)
            if executor["mode"] == "specialist" and runtime is None:
                return [], f"running_tasks[{index}] specialist lacks a real runtime binding"
            if attempt_runtime_fields and runtime is None:
                return [], f"running_tasks[{index}] runtime binding is invalid"
        markers.append({
            "index": index,
            "task_key": task_key,
            "attempt_id": attempt_id,
            **({"contract_version": 7, "executor": attempt["executor"]} if attempt.get("contract_version") == 7 else {}),
        })

    # Every running attempt needs exactly one marker.  This catches a state
    # that would otherwise look resumable while silently losing a worker.
    for task_key, task in tasks.items():
        if not isinstance(task, dict) or task.get("status") != "running":
            continue
        attempts = task.get("attempts")
        running_attempts = [item for item in attempts if isinstance(item, dict) and item.get("status") == "running"] if isinstance(attempts, list) else []
        for attempt in running_attempts:
            count = sum(1 for marker in markers if marker["task_key"] == task_key and marker["attempt_id"] == attempt.get("attempt_id"))
            if count != 1:
                return [], f"running attempt {task_key}/{attempt.get('attempt_id')} has {count} markers"
    return markers, None


def _runtime_pair(record: object) -> tuple[str, int] | None:
    if not isinstance(record, dict):
        return None
    present = [field in record for field in ("runtime_task_id", "runtime_generation")]
    if not any(present):
        return None
    if not all(present):
        return None
    runtime_id = record.get("runtime_task_id")
    generation = record.get("runtime_generation")
    if not isinstance(runtime_id, str) or not runtime_id.strip() or type(generation) is not int or generation < 1:
        return None
    return runtime_id, generation


def _safe_attempt_paths(root: Path, attempt: dict[str, Any]) -> tuple[str, str] | None:
    attempt_dir = attempt.get("attempt_dir")
    output_file = attempt.get("output_file")
    if not isinstance(attempt_dir, str) or not isinstance(output_file, str):
        return None
    try:
        attempt_path = SECURITY.lexical_path(root, attempt_dir)
        output_path = SECURITY.lexical_path(root, output_file)
        output_path.relative_to(attempt_path)
    except (SECURITY.SecurityError, ValueError):
        return None
    return attempt_dir, output_file


def _read_optional(root: Path, relative: str, label: str):
    try:
        return SECURITY.read_relative(root, relative, label)
    except SECURITY.SecurityError:
        return None


def _is_markdown_attempt_output(task_key: object, task: dict[str, Any], output_file: object) -> bool:
    """Recognize the registered Markdown result exceptions.

    All other official attempt outputs are JSON and carry their task/attempt
    identity in the payload.  Reply and report Markdown carry that identity in
    the checked state paths instead, then go through their normal business
    validator after recovery.
    """
    return (
        isinstance(output_file, str)
        and Path(output_file).suffix.casefold() == ".md"
        and (
            (task_key == "report" and task.get("agent") == "report")
            or (
                task.get("agent") == "reply"
                and isinstance(task_key, str)
                and task_key.startswith("reply:")
            )
        )
    )


def _inspect_interrupted_attempt(
    root: Path,
    task_key: str,
    task: dict[str, Any],
    attempt: dict[str, Any],
    running_task_keys: set[str],
) -> dict[str, Any]:
    """Classify one immutable interrupted attempt without changing state."""
    attempt_id = attempt.get("attempt_id")
    result: dict[str, Any] = {
        "task_key": task_key,
        "attempt_id": attempt_id,
        "status": "interrupted",
        "attempt_dir": attempt.get("attempt_dir"),
        "output_file": attempt.get("output_file"),
        "action": "start_next_attempt",
        "recoverable": False,
    }
    reasons: list[str] = []
    if not isinstance(attempt_id, str) or not ATTEMPT_ID_RE.fullmatch(attempt_id):
        reasons.append("attempt_id is invalid")
    if task.get("status") != "interrupted":
        reasons.append("task status is not interrupted")
    if task.get("selected_attempt") is not None:
        reasons.append("task already has a selected attempt")
    if task_key in running_task_keys:
        reasons.append("task has an active running marker")
    is_v7 = attempt.get("contract_version") == 7
    executor = attempt.get("executor") if is_v7 else None
    local_coordinator = (
        is_v7
        and isinstance(executor, dict)
        and executor.get("mode") == "coordinator"
        and "runtime_task_id" not in attempt
        and "runtime_generation" not in attempt
    )
    if is_v7:
        if (
            not isinstance(executor, dict)
            or executor.get("mode") not in {"specialist", "coordinator"}
            or not isinstance(executor.get("execution_id"), str)
            or EXECUTION_ID_RE.fullmatch(executor["execution_id"]) is None
        ):
            reasons.append("v7 executor identity is invalid")
        elif local_coordinator:
            # A local coordinator execution has no native session to resume.
            # Its execution_id is an audit identity, not a runtime identifier.
            reasons.append("local coordinator execution has no resumable native session")
        elif executor.get("mode") == "specialist" and _runtime_pair(attempt) is None:
            reasons.append("v7 specialist lacks a real runtime binding")
    paths = _safe_attempt_paths(root, attempt)
    if paths is None:
        reasons.append("attempt paths are invalid")
    runtime = _runtime_pair(attempt)
    if runtime is not None:
        result.update({"runtime_task_id": runtime[0], "runtime_generation": runtime[1]})
    elif not local_coordinator:
        reasons.append("runtime tuple is unavailable")

    if not reasons and paths is not None:
        _attempt_dir, output_file = paths
        output_present = False
        try:
            output_path = SECURITY.lexical_path(root, output_file)
            output_present = output_path.exists() or output_path.is_symlink()
        except SECURITY.SecurityError:
            reasons.append("existing output path is invalid")
        output = _read_optional(root, output_file, "interrupted attempt output")
        if output_present and output is None:
            reasons.append("existing output is unreadable")
        elif output is not None:
            try:
                if _is_markdown_attempt_output(task_key, task, output_file):
                    SECURITY.decode_text(output, "interrupted attempt Markdown output")
                else:
                    payload = SECURITY.parse_json(output, "interrupted attempt output")
                    SECURITY.validate_root_selected_attempt(
                        root,
                        task_key,
                        attempt_id,
                        attempt.get("attempt_dir"),
                        output_file,
                        payload=payload,
                        label="interrupted attempt output",
                    )
            except SECURITY.SecurityError:
                reasons.append("existing output is invalid")
            else:
                expected_hash = attempt.get("result_sha256")
                if expected_hash is not None and expected_hash != output.digest:
                    reasons.append("existing output SHA-256 does not match state")
                artifacts = attempt.get("artifact_files", [])
                if not isinstance(artifacts, list) or any(
                    not isinstance(item, str)
                    or _read_optional(root, item, "interrupted attempt artifact") is None
                    for item in artifacts
                ):
                    reasons.append("existing output artifact is unavailable")
                if not reasons:
                    # The output is handed to the normal validator or
                    # candidate gate after the coordinator reactivates this
                    # exact attempt.  This checkpoint never selects it.
                    result.update({
                        "action": "reuse_existing_output",
                        "recoverable": True,
                        "result_sha256": output.digest,
                        "hash_registered": isinstance(expected_hash, str),
                    })
        else:
            tracking = _read_optional(
                root, f"{_attempt_dir}/{TRACKING_NAME}", "interrupted attempt tracking"
            )
            if tracking is None:
                result.update({"action": "resume_same_attempt", "recoverable": True})
            else:
                try:
                    tracking_value = SECURITY.parse_json(
                        tracking, "interrupted attempt tracking"
                    )
                except SECURITY.SecurityError:
                    reasons.append("preflight tracking is invalid")
                else:
                    recorded_runtime = tracking_value.get("init_snapshot")
                    recorded_runtime = (
                        recorded_runtime.get("runtime_binding")
                        if isinstance(recorded_runtime, dict)
                        else None
                    )
                    if (
                        tracking_value.get("task_key") != task_key
                        or tracking_value.get("attempt_id") != attempt_id
                        or tracking_value.get("terminal") not in {None, "publishing"}
                        or not isinstance(recorded_runtime, dict)
                        or (
                            recorded_runtime.get("runtime_task_id"),
                            recorded_runtime.get("runtime_generation"),
                        ) != runtime
                    ):
                        reasons.append("preflight tracking identity is not resumable")
                    else:
                        seen = tracking_value.get("seen_hashes")
                        repair_count = tracking_value.get("repair_count")
                        if (
                            not isinstance(seen, list)
                            or any(not isinstance(item, str) or SHA256_RE.fullmatch(item) is None for item in seen)
                            or len(set(seen)) != len(seen)
                            or type(repair_count) is not int
                            or repair_count != max(0, len(seen) - 1)
                            or repair_count > 3
                        ):
                            reasons.append("preflight repair tracking is invalid")
                        else:
                            result.update({
                                "action": "resume_same_attempt",
                                "recoverable": True,
                                "draft_file": f"{_attempt_dir}/{DRAFT_NAME}",
                                "tracking_file": f"{_attempt_dir}/{TRACKING_NAME}",
                                "repair_count": repair_count,
                                "seen_hashes": list(seen),
                            })
    if not result["recoverable"]:
        result["reason"] = "; ".join(dict.fromkeys(reasons)) or "interrupted attempt is not recoverable"
        result["recommendation"] = (
            "preserve this attempt and its files, then create a new attempt with a new coordinator execution"
            if local_coordinator
            else "create a new attempt with a new runtime; preserve this attempt and its files"
        )
    return result


def _interrupted_candidates(root: Path, state: dict[str, Any]) -> list[dict[str, Any]]:
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return []
    running = state.get("running_tasks")
    running_task_keys = {
        marker.get("task_key")
        for marker in running
        if isinstance(marker, dict) and isinstance(marker.get("task_key"), str)
    } if isinstance(running, list) else set()
    candidates: list[dict[str, Any]] = []
    for task_key in sorted(tasks):
        task = tasks[task_key]
        if not isinstance(task, dict) or not isinstance(task.get("attempts"), list):
            continue
        for attempt in task["attempts"]:
            if isinstance(attempt, dict) and attempt.get("status") == "interrupted":
                candidates.append(
                    _inspect_interrupted_attempt(
                        root, task_key, task, attempt, running_task_keys
                    )
                )
    return candidates


def recovery_decision(
    workspace_root: Path,
    *,
    state_path: Path | None = None,
    trigger: str = "continue",
) -> dict[str, Any]:
    """Return the checkpoint decision for a coordinator recovery event.

    ``trigger`` is deliberately informational.  Continue, model changes and
    stage failures all inspect and return the same checkpoint; none may
    archive the case or create a replacement attempt in this entry point.
    """
    if trigger not in TRIGGERS:
        raise RecoveryError(f"trigger must be one of {sorted(TRIGGERS)}")
    root = _absolute(Path(workspace_root))
    archive_runs = _archived_runs(root)
    root_exists = root.exists() or root.is_symlink()
    if root.is_symlink():
        return _manual(root, trigger, "workspace_root must not be a symlink", archive_runs)
    if not root_exists or not root.is_dir():
        return _manual(root, trigger, "workspace_root is missing", archive_runs)
    try:
        empty = next(root.iterdir(), None) is None
    except OSError as exc:
        return _manual(root, trigger, f"workspace_root is unreadable: {exc}", archive_runs)
    if empty:
        reason = "workspace_root is empty while archived runs exist" if archive_runs else "workspace_root is empty"
        return _manual(root, trigger, reason, archive_runs)
    path = _absolute(state_path) if state_path is not None else root / "workflow_state.json"
    if path.parent != root or path.name != "workflow_state.json":
        return _manual(root, trigger, "state path does not belong to workspace_root", archive_runs)
    try:
        state = _read_state(path)
    except RecoveryError as exc:
        return _manual(root, trigger, str(exc), archive_runs)
    running, running_error = _running_markers(state)
    selected = _selected_pointers(state)
    if running_error is not None:
        return _manual(root, trigger, running_error, archive_runs, state=state, selected=selected)
    interrupted = _interrupted_candidates(root, state)
    recoverable_interrupted = [item for item in interrupted if item.get("recoverable")]
    if any(
        item.get("action") in {"reuse_existing_output", "resume_same_attempt"}
        for item in recoverable_interrupted
    ):
        decision = "resume_interrupted"
    elif running:
        decision = "reconcile_running"
    elif selected:
        decision = "resume_selected"
    elif interrupted:
        # The root is still usable, but the old interrupted work lacks the
        # exact files/runtime needed for same-attempt continuation.  The
        # coordinator may register one fresh attempt after preserving it.
        decision = "start_next_attempt"
    else:
        decision = "resume_checkpoint"
    return {
        "status": "ready",
        "decision": decision,
        "trigger": trigger,
        "workspace_root": str(root),
        "state_file": str(path),
        "revision": state["revision"],
        "running_tasks": running,
        "selected_pointers": selected,
        "interrupted_attempts": interrupted,
        "recovery_candidates": recoverable_interrupted,
        "checkpoint": {
            "workspace_root": str(root),
            "state_file": str(path),
            "revision": state["revision"],
            "decision": decision,
            "running_tasks": running,
            "selected_pointers": selected,
            "interrupted_attempts": interrupted,
            "recovery_candidates": recoverable_interrupted,
        },
        "archive_runs": archive_runs,
        "restart_performed": False,
    }


def _manual(
    root: Path,
    trigger: str,
    reason: str,
    archive_runs: list[str],
    *,
    state: dict[str, Any] | None = None,
    selected: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "status": "manual_recovery_required",
        "decision": "manual_recovery_required",
        "trigger": trigger,
        "workspace_root": str(root),
        "state_file": str(root / "workflow_state.json"),
        "revision": state.get("revision") if isinstance(state, dict) else None,
        "reason": reason,
        "running_tasks": [],
        "selected_pointers": selected or [],
        "interrupted_attempts": [],
        "recovery_candidates": [],
        "checkpoint": {
            "workspace_root": str(root),
            "state_file": str(root / "workflow_state.json"),
            "revision": state.get("revision") if isinstance(state, dict) else None,
            "decision": "manual_recovery_required",
            "running_tasks": [],
            "selected_pointers": selected or [],
            "interrupted_attempts": [],
            "recovery_candidates": [],
        },
        "archive_runs": archive_runs,
        "restart_performed": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--trigger", choices=sorted(TRIGGERS), default="continue")
    try:
        args = parser.parse_args(argv)
        result = recovery_decision(args.workspace_root, state_path=args.state, trigger=args.trigger)
    except SystemExit:
        raise
    except RecoveryError as exc:
        print(json.dumps({"status": "manual_recovery_required", "decision": "manual_recovery_required", "reason": str(exc), "restart_performed": False}, ensure_ascii=False, separators=(",", ":")))
        return 2
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result["status"] == "ready" else 2


if __name__ == "__main__":
    raise SystemExit(main())
