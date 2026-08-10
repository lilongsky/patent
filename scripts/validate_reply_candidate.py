#!/usr/bin/env python3
"""Validate and atomically select one Reply V1 candidate attempt.

Without ``--apply`` this is a read-only candidate gate.  With ``--apply`` it
revalidates the *locked* live state and makes the completion/selection/status
transition in one ``update_workflow_state`` transaction.  A coordinator must
not assemble that transition with generic JSON Patch calls.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import stat
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VALIDATOR = _load_module("reply_validator", ROOT / "scripts" / "validate_reply_round.py")
UPDATER = _load_module("reply_candidate_updater", ROOT / "scripts" / "update_workflow_state.py")

AMENDMENT_RE = re.compile(r"^amendment-review:oa_(\d{2})$")
PRECHECK_RE = re.compile(r"^reply-review-precheck:oa_(\d{2})$")
REVIEW_RE = re.compile(r"^reply-review:oa_(\d{2})$")
REPLY_RE = re.compile(r"^reply:oa_(\d{2})$")
CASE_DOCUMENT_RE = re.compile(r"^case-document:oa_(\d{2}):([a-z][a-z0-9_]*)$")
RECHECK_JUDGE_RE = re.compile(r"^reply-judge:oa_(\d{2})$")


class CandidateError(ValueError):
    """A deliberately content-free candidate eligibility failure."""


def _fail(message: str) -> int:
    print(f"CANDIDATE GATE: {message}")
    return 1


def _deep_copy(value: Any) -> Any:
    return json.loads(json.dumps(value))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve(root: Path, relative: object, label: str) -> Path:
    if not isinstance(relative, str) or not relative:
        raise CandidateError(f"{label} is missing")
    raw = Path(relative)
    if raw.is_absolute() or any(part in {"", ".", ".."} for part in raw.parts):
        raise CandidateError(f"{label} is not task-relative")
    current = root
    for part in raw.parts:
        current /= part
        if current.is_symlink():
            raise CandidateError(f"{label} has an untrusted symlink")
    try:
        resolved = current.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        raise CandidateError(f"{label} is unreadable") from exc
    try:
        mode = resolved.stat().st_mode
    except OSError as exc:
        raise CandidateError(f"{label} is unreadable") from exc
    if not stat.S_ISREG(mode):
        raise CandidateError(f"{label} is not a regular file")
    return resolved


def _load_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateError(f"{label} is unreadable") from exc
    if not isinstance(value, dict):
        raise CandidateError(f"{label} is not an object")
    return value


def _json_pointer_token(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _context(candidate_key: str) -> dict[str, str]:
    match = CASE_DOCUMENT_RE.fullmatch(candidate_key)
    if match:
        number, role = match.groups()
        return {
            "kind": "case_document",
            "number": number,
            "role": role,
            "stage": f"case_document_oa_{number}_{role}",
            "agent": "fetch",
            "pointer_field": "selected_case_documents",
            "round_id": f"oa_{number}_reply",
        }
    match = RECHECK_JUDGE_RE.fullmatch(candidate_key)
    if match:
        number = match.group(1)
        return {
            "kind": "recheck",
            "number": number,
            "stage": "reply-judge",
            "agent": "judge",
            "pointer_field": "selected_evidence_recheck",
            "round_id": f"oa_{number}_reply",
        }
    for expression, stage, agent, pointer_field in (
        (AMENDMENT_RE, "amendment-review", "amendment-review", "selected_amendment_review"),
        (PRECHECK_RE, "reply-review-precheck", "reply-review", "selected_reply_precheck"),
        (REVIEW_RE, "reply-review", "reply-review", "selected_reply_review"),
        (REPLY_RE, "reply", "reply", "selected_reply"),
    ):
        match = expression.fullmatch(candidate_key)
        if match:
            number = match.group(1)
            return {
                "kind": "stage",
                "number": number,
                "stage": stage,
                "agent": agent,
                "pointer_field": pointer_field,
                "round_id": f"oa_{number}_reply",
            }
    raise CandidateError("unsupported task key")


def _registered_attempt(
    state: dict[str, Any], candidate_key: str, attempt_id: str, context: dict[str, str]
) -> tuple[dict[str, Any], dict[str, Any], int]:
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        raise CandidateError("tasks is invalid")
    task = tasks.get(candidate_key)
    if not isinstance(task, dict) or task.get("agent") != context["agent"]:
        raise CandidateError("candidate task is not registered")
    if task.get("reply_round_id") != context["round_id"]:
        raise CandidateError("candidate task has another reply round")
    attempts = task.get("attempts")
    if not isinstance(attempts, list):
        raise CandidateError("candidate task attempts are invalid")
    for index, attempt in enumerate(attempts):
        if isinstance(attempt, dict) and attempt.get("attempt_id") == attempt_id:
            return task, attempt, index
    raise CandidateError("candidate attempt is not registered")


def _round_state(state: dict[str, Any], round_id: str) -> dict[str, Any]:
    rounds = state.get("reply_rounds")
    if not isinstance(rounds, dict) or not isinstance(rounds.get(round_id), dict):
        raise CandidateError("reply round is not registered")
    return rounds[round_id]


def _exact_attempt_paths(
    task_dir: Path,
    attempt: dict[str, Any],
    context: dict[str, str],
    attempt_id: str,
    *,
    outcome: str | None,
    strict_reply: bool,
) -> tuple[Path, Path | None]:
    attempt_dir = (
        f"attempts/{context['stage']}/{attempt_id}"
        if context["kind"] == "case_document"
        else f"attempts/{context['stage'].replace('-', '_')}_oa_{context['number']}/{attempt_id}"
    )
    if attempt.get("attempt_dir") != attempt_dir:
        raise CandidateError("candidate attempt_dir is not exact")
    if context["agent"] == "reply":
        if outcome not in VALIDATOR.OUTPUT_NAMES:
            raise CandidateError("reply-review outcome has no delivery Markdown")
        delivery_file = VALIDATOR.expected_output(context["round_id"], outcome)
        expected_output = f"{attempt_dir}/{Path(delivery_file).name}"
        if strict_reply:
            if attempt.get("output_file") != expected_output:
                raise CandidateError("reply attempt output_file is not exact")
            if attempt.get("delivery_file") != delivery_file:
                raise CandidateError("reply delivery_file is not canonical")
        else:
            expected_output = attempt.get("output_file")
            delivery_file = attempt.get("delivery_file")
        return (
            _resolve(task_dir, expected_output, "attempt-local output_file"),
            _resolve(task_dir, delivery_file, "delivery_file"),
        )
    expected_output = f"{attempt_dir}/result.json"
    if attempt.get("output_file") != expected_output:
        raise CandidateError("candidate output_file is not exact")
    return _resolve(task_dir, expected_output, "candidate result_file"), None


def _require_stored_hash(attempt: dict[str, Any], output_path: Path) -> str:
    stored = attempt.get("result_sha256")
    if not VALIDATOR.valid_hash(stored):
        raise CandidateError("candidate result_sha256 is invalid")
    actual = _sha256_file(output_path)
    if stored != actual:
        raise CandidateError("candidate result_sha256 mismatch")
    return actual


def _reply_outcome(task_dir: Path, round_state: dict[str, Any]) -> str:
    pointer = round_state.get("selected_reply_review")
    if not isinstance(pointer, dict):
        raise CandidateError("selected reply-review pointer is missing")
    result_path = _resolve(task_dir, pointer.get("result_file"), "selected reply-review result_file")
    result = _load_json(result_path, "selected reply-review result")
    outcome = result.get("outcome")
    if outcome not in VALIDATOR.OUTPUT_NAMES:
        raise CandidateError("selected reply-review outcome has no delivery Markdown")
    return outcome


def _validate_anchor(
    task_dir: Path,
    attempt: dict[str, Any],
    candidate_result: dict[str, Any],
    context: dict[str, str],
    attempt_id: str,
) -> None:
    attempt_dir = f"attempts/amendment_review_oa_{context['number']}/{attempt_id}"
    expected_anchor = f"{attempt_dir}/claim_anchors.json"
    if attempt.get("claim_anchor_file") != expected_anchor:
        raise CandidateError("state claim_anchor_file is not exact")
    input_files = attempt.get("input_files")
    artifact_files = attempt.get("artifact_files")
    if not isinstance(input_files, list) or input_files.count(expected_anchor) != 1:
        raise CandidateError("state input_files missing exact claim_anchors.json")
    if not isinstance(artifact_files, list) or artifact_files.count(expected_anchor) != 1:
        raise CandidateError("state artifact_files missing exact claim_anchors.json")
    registered_sha = attempt.get("claim_anchor_sha256")
    if not VALIDATOR.valid_hash(registered_sha):
        raise CandidateError("state claim_anchor_sha256 is invalid")
    if candidate_result.get("claim_anchor_file") != expected_anchor:
        raise CandidateError("candidate claim_anchor_file does not match state")
    if candidate_result.get("claim_anchor_sha256") != registered_sha:
        raise CandidateError("candidate claim_anchor_sha256 does not match state")
    anchor_path = _resolve(task_dir, expected_anchor, "claim_anchors.json")
    if _sha256_file(anchor_path) != registered_sha:
        raise CandidateError("claim_anchor_sha256 mismatch")


def _remove_corrupt_delivery_if_safe(
    task_dir: Path,
    attempt_path: Path,
    delivery_path: Path | None,
    round_state: dict[str, Any],
    context: dict[str, str],
) -> None:
    """Legacy read-only gate cleanup; never used by atomic ``--apply``."""
    if delivery_path is None or delivery_path == attempt_path:
        return
    try:
        outcome = _reply_outcome(task_dir, round_state)
    except CandidateError:
        return
    expected = (task_dir / VALIDATOR.expected_output(context["round_id"], outcome)).resolve()
    if delivery_path != expected:
        return
    try:
        delivery_path.unlink()
    except OSError:
        pass


def _pending_marker_index(
    state: dict[str, Any],
    task: dict[str, Any],
    attempt: dict[str, Any],
    candidate_key: str,
    attempt_id: str,
    context: dict[str, str],
) -> int:
    if task.get("status") != "running" or task.get("selected_attempt") is not None:
        raise CandidateError("candidate task is not pending selection")
    if attempt.get("status") != "running":
        raise CandidateError("candidate attempt is not pending selection")
    running = state.get("running_tasks")
    if not isinstance(running, list):
        raise CandidateError("running_tasks is invalid")
    indexes = [
        index for index, item in enumerate(running)
        if isinstance(item, dict)
        and item.get("task_key") == candidate_key
        and item.get("attempt_id") == attempt_id
    ]
    if len(indexes) != 1:
        raise CandidateError("candidate running marker is missing or duplicated")
    marker = running[indexes[0]]
    expected = {
        "task_key": candidate_key,
        "agent": context["agent"],
        "attempt_id": attempt_id,
        "attempt_dir": attempt.get("attempt_dir"),
        "output_file": attempt.get("output_file"),
        "input_files": attempt.get("input_files"),
        "status": "running",
    }
    if any(marker.get(key) != value for key, value in expected.items()):
        raise CandidateError("candidate running marker does not match attempt")
    return indexes[0]


def _require_pending_round(round_state: dict[str, Any], context: dict[str, str]) -> None:
    if context["kind"] == "case_document":
        if round_state.get("status") != "input_ready":
            raise CandidateError("case-document selection requires input_ready round")
        selected = round_state.get("selected_case_documents")
        if selected is not None and not isinstance(selected, dict):
            raise CandidateError("selected case-document pointers are invalid")
        if isinstance(selected, dict) and context["role"] in selected:
            raise CandidateError("case-document role is already selected")
        return
    if context["kind"] == "recheck":
        if (
            round_state.get("status") != "reply_prechecked"
            or not isinstance(round_state.get("selected_reply_precheck"), dict)
            or round_state.get("selected_evidence_recheck") is not None
        ):
            raise CandidateError("evidence recheck is not pending selection")
        return
    pointer = context["pointer_field"]
    expected_status = {
        "selected_amendment_review": "input_ready",
        "selected_reply_precheck": "amendment_reviewed",
        "selected_reply_review": (
            "reply_prechecked" if round_state.get("selected_reply_precheck") is not None else "amendment_reviewed"
        ),
        "selected_reply": "reply_reviewed",
    }[pointer]
    if round_state.get("status") != expected_status or round_state.get(pointer) is not None:
        raise CandidateError("reply round is not pending this candidate")
    if pointer == "selected_amendment_review" and (
        round_state.get("selected_reply_precheck") is not None
        or round_state.get("selected_reply_review") is not None
        or round_state.get("selected_reply") is not None
    ):
        raise CandidateError("input-ready round has downstream selected pointers")
    if pointer in {"selected_reply_precheck", "selected_reply_review"} and round_state.get("selected_reply") is not None:
        raise CandidateError("amendment-review checkpoint has reply pointer")


def _validate_round_candidate(task_dir: Path, state: dict[str, Any]) -> None:
    errors: list[str] = []
    VALIDATOR.validate_reply_rounds(task_dir, state, errors)
    if errors:
        raise CandidateError(_sanitize_error(errors[0]))


def _judge_only_recheck_pointer(
    task_dir: Path,
    state: dict[str, Any],
    round_state: dict[str, Any],
    judge_pointer: dict[str, Any],
) -> dict[str, Any]:
    """Build the one legal first pointer for the judge-only rerun route."""
    if round_state.get("selected_evidence_recheck") is not None:
        raise CandidateError("evidence recheck is already selected")
    if round_state.get("status") != "reply_prechecked":
        raise CandidateError("judge-only evidence recheck requires reply_prechecked round")
    precheck_pointer = round_state.get("selected_reply_precheck")
    if not isinstance(precheck_pointer, dict):
        raise CandidateError("judge-only evidence recheck requires selected precheck")
    precheck_path = _resolve(task_dir, precheck_pointer.get("result_file"), "selected precheck result_file")
    precheck = _load_json(precheck_path, "selected precheck result")
    if precheck.get("route") != "reuse_feature_compare_rerun_judge":
        raise CandidateError("judge-only evidence recheck requires reuse_feature_compare_rerun_judge route")
    errors: list[str] = []
    doc_ids = VALIDATOR.selected_root_judge_doc_ids(task_dir, state, errors)
    if errors:
        raise CandidateError(_sanitize_error(errors[0]))
    if doc_ids is None:
        doc_ids = sorted(VALIDATOR.selected_prior_art_doc_ids(state, errors))
        if errors:
            raise CandidateError(_sanitize_error(errors[0]))
    if not isinstance(doc_ids, list) or not doc_ids:
        raise CandidateError("judge-only evidence recheck requires selected root-judge literature")
    return {
        "mode": "judge_only",
        "existing_doc_ids": doc_ids,
        "judge": judge_pointer,
    }


def _sanitize_error(value: str) -> str:
    value = re.sub(r'(argument_summary|text|full_text)\s*[:：]\s*"[^"]{20,}"', r'\1: "[REDACTED]"', value)
    return re.sub(r'(argument_summary|text|full_text)\s*[:：]\s*.{20,}', r'\1: [REDACTED]', value)


def evaluate_candidate(
    task_dir: Path,
    state: dict[str, Any],
    candidate_key: str,
    attempt_id: str,
    *,
    cleanup_delivery: bool,
) -> dict[str, Any]:
    """Return a validated selected-state projection without mutating ``state``."""
    context = _context(candidate_key)
    task, attempt, attempt_index = _registered_attempt(state, candidate_key, attempt_id, context)
    round_state = _round_state(state, context["round_id"])
    if attempt.get("status") not in {"running", "completed", "late_completed"}:
        raise CandidateError("candidate attempt is not completed or pending")

    reply_outcome = _reply_outcome(task_dir, round_state) if context["agent"] == "reply" else None
    output_path, delivery_path = _exact_attempt_paths(
        task_dir,
        attempt,
        context,
        attempt_id,
        outcome=reply_outcome,
        strict_reply=not cleanup_delivery,
    )
    result_sha256 = _require_stored_hash(attempt, output_path)
    if delivery_path is not None:
        if _sha256_file(delivery_path) != result_sha256:
            if cleanup_delivery:
                _remove_corrupt_delivery_if_safe(task_dir, output_path, delivery_path, round_state, context)
            raise CandidateError("attempt-local and delivery hash mismatch")

    candidate_result: dict[str, Any] | None = None
    if context["agent"] != "reply":
        candidate_result = _load_json(output_path, "candidate result")
        if candidate_result.get("task_key") != candidate_key or candidate_result.get("attempt_id") != attempt_id:
            raise CandidateError("candidate result identity mismatch")
        if context["kind"] == "case_document":
            manifest_errors: list[str] = []
            manifest, _hashes = VALIDATOR.validate_manifest(
                task_dir, context["round_id"], round_state, manifest_errors
            )
            roles = {
                entry.get("role")
                for entry in (manifest.get("inputs", []) if isinstance(manifest, dict) else [])
                if isinstance(entry, dict)
            }
            if manifest_errors or context["role"] not in roles:
                raise CandidateError("case-document role is not in the input manifest")
            fetch_errors = VALIDATOR.FETCH_VALIDATOR.validate_result(
                candidate_result,
                "case_document",
                candidate_key,
                attempt_id,
                candidate_result.get("file_path") if isinstance(candidate_result.get("file_path"), str) else None,
                task_dir,
                output_path,
            )
            if fetch_errors:
                raise CandidateError(_sanitize_error(fetch_errors[0]))
            if candidate_result.get("status") != "success" or candidate_result.get("case_document_role") != context["role"]:
                raise CandidateError("case-document candidate is not a successful role-bound result")

    pointer: dict[str, Any] = {
        "task_key": candidate_key,
        "attempt_id": attempt_id,
        "result_sha256": result_sha256,
    }
    if context["agent"] == "reply":
        assert delivery_path is not None
        pointer["output_file"] = attempt["delivery_file"]
        pointer["attempt_output_file"] = attempt["output_file"]
    else:
        pointer["result_file"] = attempt["output_file"]

    if context["kind"] == "recheck":
        pointer = _judge_only_recheck_pointer(task_dir, state, round_state, pointer)

    if context["kind"] == "case_document":
        round_status = round_state.get("status")
        if round_status != "input_ready":
            raise CandidateError("case-document selection requires input_ready round")
    elif context["agent"] == "amendment-review":
        assert candidate_result is not None
        _validate_anchor(task_dir, attempt, candidate_result, context, attempt_id)
        gate = candidate_result.get("gate")
        gate_status = gate.get("status") if isinstance(gate, dict) else None
        status_by_gate = {
            "proceed": "amendment_reviewed",
            "draft_only": "amendment_reviewed",
            "rerun_existing_evidence": "amendment_reviewed",
            "blocked_input": "blocked",
            "blocked_full_review": "awaiting_full_review",
        }
        if gate_status not in status_by_gate:
            raise CandidateError("amendment gate.status is invalid")
        round_status = status_by_gate[gate_status]
    elif context["pointer_field"] == "selected_reply_precheck":
        assert candidate_result is not None
        route = candidate_result.get("route")
        if route not in VALIDATOR.PRECHECK_ROUTES:
            raise CandidateError("reply-review precheck route is invalid")
        round_status = "awaiting_full_review" if route == "full_review_required" else "reply_prechecked"
    elif context["agent"] == "reply-review":
        assert candidate_result is not None
        review_outcome = candidate_result.get("outcome")
        if review_outcome not in VALIDATOR.OUTCOMES:
            raise CandidateError("reply-review outcome is invalid")
        round_status = "awaiting_full_review" if review_outcome == "unassessable" else "reply_reviewed"
    elif context["kind"] == "recheck":
        round_status = round_state.get("status")
    else:
        if reply_outcome not in {"negative", "mixed", "overcome"}:
            raise CandidateError("reply candidate has invalid outcome")
        round_status = "drafted" if reply_outcome == "mixed" else "completed"

    synthetic = _deep_copy(state)
    synthetic_task = synthetic["tasks"][candidate_key]
    synthetic_attempt = synthetic_task["attempts"][attempt_index]
    synthetic_task["selected_attempt"] = attempt_id
    synthetic_task["status"] = "completed"
    synthetic_attempt["status"] = "completed"
    synthetic["running_tasks"] = [
        item for item in synthetic.get("running_tasks", [])
        if not (
            isinstance(item, dict)
            and item.get("task_key") == candidate_key
            and item.get("attempt_id") == attempt_id
        )
    ]
    synthetic_round = synthetic["reply_rounds"][context["round_id"]]
    if context["kind"] == "case_document":
        selected = synthetic_round.get("selected_case_documents")
        if selected is None:
            selected = {}
        if not isinstance(selected, dict):
            raise CandidateError("selected case-document pointers are invalid")
        selected[context["role"]] = pointer
        synthetic_round["selected_case_documents"] = selected
    elif context["kind"] == "recheck":
        synthetic_round["selected_evidence_recheck"] = pointer
    else:
        synthetic_round[context["pointer_field"]] = pointer
    if context["pointer_field"] == "selected_amendment_review":
        synthetic_round.pop("selected_reply_precheck", None)
        synthetic_round.pop("selected_reply_review", None)
        synthetic_round.pop("selected_reply", None)
    elif context["pointer_field"] == "selected_reply_precheck":
        synthetic_round.pop("selected_reply_review", None)
        synthetic_round.pop("selected_reply", None)
    elif context["pointer_field"] == "selected_reply_review":
        synthetic_round.pop("selected_reply", None)
    if context["kind"] != "recheck":
        synthetic_round["status"] = round_status
    _validate_round_candidate(task_dir, synthetic)

    return {
        "context": context,
        "task": task,
        "attempt": attempt,
        "attempt_index": attempt_index,
        "round_state": round_state,
        "pointer": pointer,
        "round_status": round_status,
        "synthetic_state": synthetic,
    }


def _selection_operations(
    state: dict[str, Any],
    selection: dict[str, Any],
    candidate_key: str,
    attempt_id: str,
) -> list[dict[str, Any]]:
    context = selection["context"]
    task, attempt, attempt_index = _registered_attempt(state, candidate_key, attempt_id, context)
    round_state = _round_state(state, context["round_id"])
    marker_index = _pending_marker_index(state, task, attempt, candidate_key, attempt_id, context)
    _require_pending_round(round_state, context)
    token = _json_pointer_token(candidate_key)
    round_token = _json_pointer_token(context["round_id"])
    pointer_field = context["pointer_field"]
    operations = [
        {"op": "replace", "path": f"/tasks/{token}/attempts/{attempt_index}/status", "value": "completed"},
        {"op": "add", "path": f"/tasks/{token}/selected_attempt", "value": attempt_id},
        {"op": "replace", "path": f"/tasks/{token}/status", "value": "completed"},
        {"op": "remove", "path": f"/running_tasks/{marker_index}"},
    ]
    if context["kind"] == "case_document":
        if round_state.get("selected_case_documents") is None:
            operations.append({
                "op": "add",
                "path": f"/reply_rounds/{round_token}/selected_case_documents",
                "value": {context["role"]: selection["pointer"]},
            })
        else:
            operations.append({
                "op": "add",
                "path": f"/reply_rounds/{round_token}/selected_case_documents/{_json_pointer_token(context['role'])}",
                "value": selection["pointer"],
            })
    elif context["kind"] == "recheck":
        operations.append({
            "op": "add",
            "path": f"/reply_rounds/{round_token}/selected_evidence_recheck",
            "value": selection["pointer"],
        })
    else:
        operations.extend([
            {"op": "add", "path": f"/reply_rounds/{round_token}/{pointer_field}", "value": selection["pointer"]},
            {"op": "replace", "path": f"/reply_rounds/{round_token}/status", "value": selection["round_status"]},
        ])
    trial = _deep_copy(state)
    UPDATER.apply_operations(trial, operations)
    if trial != selection["synthetic_state"]:
        raise CandidateError("atomic selection projection mismatch")
    return operations


def _read_state(task_dir: Path) -> tuple[Path, dict[str, Any]]:
    state_path = task_dir / "workflow_state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateError("cannot read workflow_state.json") from exc
    if not isinstance(state, dict):
        raise CandidateError("workflow_state.json root is not an object")
    return state_path, state


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", required=True, type=Path, help="absolute workspace root")
    parser.add_argument("--candidate-task-key", required=True)
    parser.add_argument("--candidate-attempt-id", required=True)
    parser.add_argument("--expected-revision", type=int)
    parser.add_argument("--apply", "--select", dest="apply", action="store_true")
    args = parser.parse_args()
    task_dir = args.task.resolve()
    try:
        state_path, state = _read_state(task_dir)
        if not args.apply:
            evaluate_candidate(
                task_dir, state, args.candidate_task_key, args.candidate_attempt_id, cleanup_delivery=True
            )
            print("candidate gate: OK")
            return 0
        if args.expected_revision is None:
            raise CandidateError("--apply requires --expected-revision")

        selected: dict[str, Any] = {}

        def build_operations(locked_state: dict[str, Any]) -> object:
            selection = evaluate_candidate(
                task_dir,
                locked_state,
                args.candidate_task_key,
                args.candidate_attempt_id,
                cleanup_delivery=False,
            )
            selected.update(selection)
            return _selection_operations(
                locked_state, selection, args.candidate_task_key, args.candidate_attempt_id
            )

        revision = UPDATER.update_state_checked(state_path, args.expected_revision, build_operations)
    except (OSError, ValueError, json.JSONDecodeError, CandidateError) as exc:
        return _fail(_sanitize_error(str(exc)))
    context = selected["context"]
    print(
        "candidate selection: OK "
        f"stage={context['agent']} round_status={selected['round_status']} revision={revision}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
