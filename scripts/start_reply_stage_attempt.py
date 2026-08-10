#!/usr/bin/env python3
"""Atomically register one Reply V1 review/writing attempt before an agent runs.

This is deliberately separate from ``start_reply_case_document_attempt.py``: the
case-document lifecycle has a role-specific import contract, while these reply
stages have a small ordered state machine.  Both use the same atomic workflow
state updater.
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


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = (ROOT / "workspace").resolve()
UPDATER_PATH = ROOT / "scripts" / "update_workflow_state.py"
UPDATER_SPEC = importlib.util.spec_from_file_location("reply_stage_updater", UPDATER_PATH)
assert UPDATER_SPEC and UPDATER_SPEC.loader
UPDATER = importlib.util.module_from_spec(UPDATER_SPEC)
UPDATER_SPEC.loader.exec_module(UPDATER)
WORKFLOW_VALIDATOR_PATH = ROOT / "scripts" / "validate_workflow_contract.py"
WORKFLOW_VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "reply_stage_workflow_validator", WORKFLOW_VALIDATOR_PATH
)
assert WORKFLOW_VALIDATOR_SPEC and WORKFLOW_VALIDATOR_SPEC.loader
WORKFLOW_VALIDATOR = importlib.util.module_from_spec(WORKFLOW_VALIDATOR_SPEC)
WORKFLOW_VALIDATOR_SPEC.loader.exec_module(WORKFLOW_VALIDATOR)
REPLY_VALIDATOR_PATH = ROOT / "scripts" / "validate_reply_round.py"
REPLY_VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "reply_stage_reply_validator", REPLY_VALIDATOR_PATH
)
assert REPLY_VALIDATOR_SPEC and REPLY_VALIDATOR_SPEC.loader
REPLY_VALIDATOR = importlib.util.module_from_spec(REPLY_VALIDATOR_SPEC)
REPLY_VALIDATOR_SPEC.loader.exec_module(REPLY_VALIDATOR)


ATTEMPT_RE = re.compile(r"^attempt_(\d{3})$")
STAGE_RE = re.compile(r"^(amendment-review|reply-review-precheck|reply-review|reply)$")
STAGE_TASK_RE = re.compile(r"^(amendment-review|reply-review-precheck|reply-review|reply):oa_(\d{2})$")

STAGE_AGENT = {
    "amendment-review": "amendment-review",
    "reply-review-precheck": "reply-review",
    "reply-review": "reply-review",
    "reply": "reply",
}

STAGE_STATUS = {
    "amendment-review": "input_ready",
    "reply-review-precheck": "amendment_reviewed",
    "reply-review": "amendment_reviewed",
    "reply": "reply_reviewed",
}


def json_pointer_token(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def read_state(value: Path) -> tuple[Path, dict]:
    raw = Path(value)
    if not raw.is_absolute() or raw.name != "workflow_state.json" or raw.is_symlink():
        raise ValueError("state must be a non-symlink workflow_state.json")
    try:
        relative = raw.relative_to(WORKSPACE)
    except ValueError as exc:
        raise ValueError("state must belong to this repository workspace/<case>") from exc
    if len(relative.parts) != 2 or ".." in relative.parts:
        raise ValueError("state must belong to this repository workspace/<case>")
    current = WORKSPACE
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise ValueError("state has an untrusted symlink")
    path = raw.resolve(strict=True)
    if path.parent.parent != WORKSPACE or not path.is_file():
        raise ValueError("state must belong to this repository workspace/<case>")
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"state is unreadable: {exc}") from exc
    if not isinstance(state, dict):
        raise ValueError("state must be an object")
    return path, state


def preflight_state(state_path: Path) -> None:
    errors = WORKFLOW_VALIDATOR.validate_task_workspace(state_path.parent)
    if errors:
        raise ValueError(f"state preflight failed: {errors[0]}")


def resolve_regular_file(root: Path, relative: object, label: str) -> Path:
    if not isinstance(relative, str) or not relative:
        raise ValueError(f"{label} must be a non-empty task-relative path")
    path = Path(relative)
    if path.is_absolute():
        raise ValueError(f"{label} must be task-relative")
    current = root
    for part in path.parts:
        current /= part
        if current.is_symlink():
            raise ValueError(f"{label} has an untrusted symlink")
    try:
        resolved = (root / path).resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{label} escapes or is unreadable") from exc
    if not stat.S_ISREG(os.lstat(resolved).st_mode):
        raise ValueError(f"{label} must be a regular file")
    return resolved


def reject_untrusted_attempt_dir(root: Path, relative: str) -> Path:
    candidate = root / relative
    current = root
    for part in Path(relative).parts:
        current /= part
        if current.is_symlink():
            raise ValueError("attempt_dir has an untrusted symlink")
        if current.exists() and current != candidate and not current.is_dir():
            raise ValueError("attempt_dir parent is not a directory")
    if candidate.exists() or candidate.is_symlink():
        raise ValueError("attempt_dir already exists")
    return candidate


def create_attempt_dir(root: Path, relative: str) -> Path:
    current = root
    parts = Path(relative).parts
    for index, part in enumerate(parts):
        current /= part
        if current.is_symlink():
            raise OSError("attempt_dir has an untrusted symlink")
        if index == len(parts) - 1:
            try:
                current.mkdir()
            except FileExistsError as exc:
                raise OSError("attempt_dir already exists") from exc
            if current.is_symlink() or not current.is_dir():
                raise OSError("attempt_dir is not a trusted directory")
            return current
        if current.exists():
            if not current.is_dir():
                raise OSError("attempt_dir parent is not a directory")
        else:
            current.mkdir()
            if current.is_symlink() or not current.is_dir():
                raise OSError("attempt_dir parent is not a trusted directory")
    raise OSError("attempt_dir is empty")


def _first_error(errors: list[str], label: str) -> None:
    if errors:
        raise ValueError(f"{label}: {errors[0]}")


def _selected_case_document_inputs(root: Path, state: dict, round_id: str, round_state: dict) -> list[str]:
    errors: list[str] = []
    manifest, _hashes = REPLY_VALIDATOR.validate_manifest(root, round_id, round_state, errors)
    if not isinstance(manifest, dict):
        _first_error(errors, "case-document prerequisites")
        raise ValueError("case-document prerequisites: input manifest is invalid")
    normalized = REPLY_VALIDATOR.validate_selected_case_documents(
        root, state, round_id, round_state, manifest, require_all=True, errors=errors
    )
    _first_error(errors, "case-document prerequisites")
    roles = [entry.get("role") for entry in manifest.get("inputs", []) if isinstance(entry, dict)]
    if not roles or any(not isinstance(role, str) or role not in normalized for role in roles):
        raise ValueError("case-document prerequisites: every manifest role must be selected")
    return [normalized[role] for role in roles]


def _selected_task_output(root: Path, state: dict, task_key: str) -> str | None:
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    if task is None:
        return None
    if not isinstance(task, dict):
        raise ValueError(f"selected prior review {task_key} is malformed")
    attempt_id = task.get("selected_attempt")
    if attempt_id is None:
        return None
    attempts = task.get("attempts")
    attempt = next(
        (item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id),
        None,
    ) if isinstance(attempts, list) else None
    if not isinstance(attempt, dict) or attempt.get("status") not in {"completed", "late_completed"}:
        raise ValueError(f"selected prior review {task_key} is incomplete")
    relative = attempt.get("output_file")
    resolve_regular_file(root, relative, f"selected prior review {task_key}")
    return relative


def _selected_root_review_inputs(root: Path, state: dict) -> list[str]:
    """Expose only the selected baseline needed to decide amendment materiality."""
    files: list[str] = []
    task_info = root / "task_info.json"
    if task_info.exists():
        resolve_regular_file(root, "task_info.json", "prior review task_info")
        files.append("task_info.json")
    feature = _selected_task_output(root, state, "feature")
    if feature is not None:
        files.append(feature)
    errors: list[str] = []
    root_state = dict(state)
    root_state["tasks"] = {
        key: task for key, task in state.get("tasks", {}).items()
        if isinstance(key, str) and isinstance(task, dict)
        and task.get("reply_round_id") is None and not key.startswith("reply-")
    } if isinstance(state.get("tasks"), dict) else {}
    if not isinstance(state.get("documents"), dict) or not state["documents"]:
        if any(
            task.get("agent") in {"compare", "judge"} and task.get("selected_attempt") is not None
            for task in root_state["tasks"].values()
        ):
            raise ValueError("selected prior review evidence has no selected documents")
        return files
    fulltexts = REPLY_VALIDATOR.selected_fetch_fulltexts(root, state, errors)
    doc_ids = REPLY_VALIDATOR.selected_prior_art_doc_ids(state, errors)
    evidence = REPLY_VALIDATOR.selected_evidence_files(
        root, root_state, errors, allowed_doc_ids=doc_ids, selected_fulltexts=fulltexts
    )
    _first_error(errors, "selected prior review prerequisites")
    files.extend(sorted(evidence))
    return files


def _selected_json_input(
    root: Path, state: dict, round_state: dict, field: str, agent: str, notice_round: int
) -> tuple[dict, str]:
    errors: list[str] = []
    result, path = REPLY_VALIDATOR.selected_json(
        root, state, round_state, field, agent, notice_round, errors
    )
    _first_error(errors, f"{agent} prerequisite")
    if not isinstance(result, dict) or path is None or not path.is_file():
        raise ValueError(f"{agent} prerequisite is unavailable")
    return result, str(path.relative_to(root))


def _selected_precheck_input(
    root: Path, state: dict, round_id: str, round_state: dict, notice_round: int
) -> tuple[dict, str]:
    errors: list[str] = []
    result, path = REPLY_VALIDATOR.selected_named_json(
        root,
        state,
        round_state,
        "selected_reply_precheck",
        "reply-review",
        f"reply-review-precheck:oa_{notice_round:02d}",
        round_id,
        errors,
    )
    _first_error(errors, "reply-review precheck prerequisite")
    if not isinstance(result, dict) or path is None or not path.is_file():
        raise ValueError("reply-review precheck prerequisite is unavailable")
    return result, str(path.relative_to(root))


def _selected_prior_art_inputs(root: Path, state: dict) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    doc_ids = REPLY_VALIDATOR.selected_prior_art_doc_ids(state, errors)
    selected = REPLY_VALIDATOR.selected_fetch_fulltexts(root, state, errors)
    _first_error(errors, "selected evidence prerequisites")
    if not doc_ids or set(selected) != doc_ids:
        raise ValueError("selected evidence prerequisites: selected D1/D2 fulltexts are incomplete")
    files: list[str] = []
    for doc_id in sorted(doc_ids):
        record = selected[doc_id]
        fulltext = record.get("file")
        result_file = record.get("result_file")
        if not isinstance(fulltext, str) or not isinstance(result_file, str):
            raise ValueError("selected evidence prerequisites: selected fetch record is incomplete")
        files.extend((fulltext, result_file))
    return files, sorted(doc_ids)


def _selected_recheck_inputs(
    root: Path, state: dict, round_id: str, round_state: dict, amendment: dict
) -> list[str]:
    """Require the selected existing-evidence rerun before review may consume it."""
    errors: list[str] = []
    task_info, task_info_path = REPLY_VALIDATOR.validate_material_task_info(
        root, round_id, round_state, amendment, errors
    )
    valid, evidence = REPLY_VALIDATOR.validate_evidence_recheck(
        root, state, round_id, round_state, amendment, task_info_path, task_info, errors
    )
    _first_error(errors, "existing evidence recheck prerequisites")
    if not valid or not evidence:
        raise ValueError("existing evidence recheck prerequisites are incomplete")
    return sorted(evidence)


def _next_attempt_id(task: object) -> str:
    if task is None:
        return "attempt_001"
    if not isinstance(task, dict):
        raise ValueError("existing stage task is invalid")
    attempts = task.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        raise ValueError("existing stage task has no attempts array")
    numbers: list[int] = []
    for attempt in attempts:
        attempt_id = attempt.get("attempt_id") if isinstance(attempt, dict) else None
        match = ATTEMPT_RE.fullmatch(attempt_id) if isinstance(attempt_id, str) else None
        if match is None:
            raise ValueError("existing stage task has an invalid attempt_id")
        numbers.append(int(match.group(1)))
    expected = max(numbers) + 1
    if expected > 999:
        raise ValueError("stage task has no safe next attempt_id")
    return f"attempt_{expected:03d}"


def stage_context(
    state_path: Path, state: dict, stage: str, notice_round: int, attempt_id: str
) -> dict:
    if not STAGE_RE.fullmatch(stage):
        raise ValueError("stage is invalid")
    if type(notice_round) is not int or not 1 < notice_round < 100:
        raise ValueError("notice_round must be 02-99")
    if not ATTEMPT_RE.fullmatch(attempt_id):
        raise ValueError("attempt_id must be attempt_NNN")
    revision = state.get("revision")
    if type(revision) is not int:
        raise ValueError("state revision must be an integer")
    round_id = f"oa_{notice_round:02d}_reply"
    rounds = state.get("reply_rounds")
    if not isinstance(rounds, dict) or not isinstance(rounds.get(round_id), dict):
        raise ValueError("reply round is not registered")
    round_state = rounds[round_id]
    if round_state.get("notice_round") != notice_round:
        raise ValueError("reply round notice number mismatch")
    expected_status = STAGE_STATUS[stage]
    if stage == "reply-review" and round_state.get("selected_reply_precheck") is not None:
        expected_status = "reply_prechecked"
    if round_state.get("status") != expected_status:
        raise ValueError(f"{stage} start requires {expected_status} round")

    root = state_path.parent
    task_key = f"{stage}:oa_{notice_round:02d}"
    attempt_dir = f"attempts/{stage.replace('-', '_')}_oa_{notice_round:02d}/{attempt_id}"
    input_files: list[str]
    evidence_doc_ids: list[str] = []
    prior_review_files: list[str] = []
    delivery_file: str | None = None

    if stage == "amendment-review":
        if round_state.get("selected_amendment_review"):
            raise ValueError("amendment-review is already selected")
        input_files = _selected_case_document_inputs(root, state, round_id, round_state)
        prior_review_files = _selected_root_review_inputs(root, state)
        input_files.extend(prior_review_files)
        output_file = f"{attempt_dir}/result.json"
    elif stage in {"reply-review-precheck", "reply-review"}:
        amendment, amendment_file = _selected_json_input(
            root, state, round_state, "selected_amendment_review", "amendment-review", notice_round
        )
        gate = amendment.get("gate") if isinstance(amendment.get("gate"), dict) else {}
        if gate.get("status") not in {"proceed", "draft_only", "rerun_existing_evidence"}:
            raise ValueError("reply-review requires an actionable amendment gate")
        evidence_files, evidence_doc_ids = _selected_prior_art_inputs(root, state)
        case_files = _selected_case_document_inputs(root, state, round_id, round_state)
        root_review_files = _selected_root_review_inputs(root, state)
        precheck_file: str | None = None
        recheck_files: list[str] = []
        if stage == "reply-review":
            if round_state.get("selected_reply_precheck") is not None:
                precheck, precheck_file = _selected_precheck_input(
                    root, state, round_id, round_state, notice_round
                )
                route = precheck.get("route")
                if route == "full_review_required":
                    raise ValueError("full-review precheck cannot start final reply-review")
                if route in {"reuse_feature_compare_rerun_judge", "rerun_feature_compare_judge"}:
                    recheck_files = _selected_recheck_inputs(root, state, round_id, round_state, amendment)
            elif gate.get("status") == "rerun_existing_evidence":
                recheck_files = _selected_recheck_inputs(root, state, round_id, round_state, amendment)
        input_files = list(dict.fromkeys([
            amendment_file,
            *([precheck_file] if precheck_file else []),
            *case_files,
            *evidence_files,
            *root_review_files,
            *recheck_files,
        ]))
        output_file = f"{attempt_dir}/result.json"
    else:
        _amendment, amendment_file = _selected_json_input(
            root, state, round_state, "selected_amendment_review", "amendment-review", notice_round
        )
        review, review_file = _selected_json_input(
            root, state, round_state, "selected_reply_review", "reply-review", notice_round
        )
        outcome = review.get("outcome")
        delivery_file = REPLY_VALIDATOR.expected_output(round_id, outcome) if isinstance(outcome, str) else None
        if delivery_file is None:
            raise ValueError("reply requires a selected reply-review outcome with Markdown")
        input_files = [amendment_file, review_file]
        output_file = f"{attempt_dir}/{Path(delivery_file).name}"

    for index, relative in enumerate(input_files):
        resolve_regular_file(root, relative, f"selected input_files[{index}]")
    return {
        "revision": revision,
        "round_id": round_id,
        "task_key": task_key,
        "stage": stage,
        "agent": STAGE_AGENT[stage],
        "attempt_id": attempt_id,
        "attempt_dir": attempt_dir,
        "output_file": output_file,
        "delivery_file": delivery_file,
        "input_files": input_files,
        "prior_review_files": prior_review_files,
        "evidence_doc_ids": evidence_doc_ids,
    }


def _restartable_task(task: object, context: dict, attempt_id: str) -> None:
    if not isinstance(task, dict):
        raise ValueError("existing stage task is invalid")
    if task.get("agent") != context["agent"] or task.get("reply_round_id") != context["round_id"]:
        raise ValueError("existing stage task identity is invalid")
    if task.get("selected_attempt") is not None or task.get("status") not in {"failed", "interrupted"}:
        raise ValueError("existing stage task is not restartable")
    attempts = task.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        raise ValueError("existing stage task has no attempts array")
    if any(not isinstance(item, dict) or item.get("status") not in {"failed", "interrupted"} for item in attempts):
        raise ValueError("existing stage task has an unreconciled attempt")
    if any(item.get("attempt_id") == attempt_id for item in attempts if isinstance(item, dict)):
        raise ValueError("attempt_id is duplicate")


def start_attempt(
    state_value: Path, expected_revision: int, stage: str, notice_round: int, attempt_id: str
) -> dict:
    state_path, state = read_state(state_value)
    preflight_state(state_path)
    context = stage_context(state_path, state, stage, notice_round, attempt_id)
    if context["revision"] != expected_revision:
        raise ValueError(f"expected revision {expected_revision}, found {context['revision']}")
    root = state_path.parent
    attempt_path = reject_untrusted_attempt_dir(root, context["attempt_dir"])
    tasks = state.get("tasks")
    running = state.get("running_tasks")
    if not isinstance(tasks, dict) or not isinstance(running, list) or any(not isinstance(item, dict) for item in running):
        raise ValueError("state tasks/running_tasks are invalid")
    task = tasks.get(context["task_key"])
    if _next_attempt_id(task) != attempt_id:
        raise ValueError(f"attempt_id must be next safe id {_next_attempt_id(task)}")
    attempt = {
        "attempt_id": attempt_id,
        "status": "running",
        "attempt_dir": context["attempt_dir"],
        "output_file": context["output_file"],
        "input_files": context["input_files"],
        "artifact_files": [],
    }
    if context["delivery_file"] is not None:
        attempt["delivery_file"] = context["delivery_file"]
    running_record = {
        "task_key": context["task_key"],
        "agent": context["agent"],
        "attempt_id": attempt_id,
        "attempt_dir": context["attempt_dir"],
        "output_file": context["output_file"],
        "input_files": context["input_files"],
        "status": "running",
    }
    task_token = json_pointer_token(context["task_key"])
    if task is None:
        operations = [{
            "op": "add", "path": f"/tasks/{task_token}", "value": {
                "agent": context["agent"], "reply_round_id": context["round_id"],
                "status": "running", "attempts": [attempt],
            },
        }]
    else:
        _restartable_task(task, context, attempt_id)
        operations = [
            {"op": "add", "path": f"/tasks/{task_token}/attempts/-", "value": attempt},
            {"op": "replace", "path": f"/tasks/{task_token}/status", "value": "running"},
        ]
    if any(item.get("task_key") == context["task_key"] for item in running):
        raise ValueError("stage task already has a running marker")
    operations.append({"op": "add", "path": "/running_tasks/-", "value": running_record})
    revision = UPDATER.update_state(state_path, expected_revision, operations)
    try:
        create_attempt_dir(root, context["attempt_dir"])
    except OSError:
        mark_interrupted(state_path, revision, context["task_key"], attempt_id)
        raise
    context["revision"] = revision
    context["attempt_dir_path"] = str(attempt_path)
    return context


def mark_interrupted(state_path: Path, expected_revision: int, task_key: str, attempt_id: str) -> int:
    _path, state = read_state(state_path)
    if state.get("revision") != expected_revision:
        raise ValueError("cannot recover attempt after concurrent state change")
    match = STAGE_TASK_RE.fullmatch(task_key)
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    if (
        match is None
        or not isinstance(task, dict)
        or task.get("agent") != STAGE_AGENT[match.group(1)]
        or task.get("reply_round_id") != f"oa_{match.group(2)}_reply"
        or task.get("selected_attempt") is not None
        or task.get("status") != "running"
    ):
        raise ValueError("registered running stage task is unavailable for interruption recovery")
    attempts = task.get("attempts")
    running = state.get("running_tasks")
    if not isinstance(attempts, list) or not isinstance(running, list):
        raise ValueError("registered running stage task is malformed")
    index = next(
        (i for i, item in enumerate(attempts)
         if isinstance(item, dict) and item.get("attempt_id") == attempt_id and item.get("status") == "running"),
        None,
    )
    marker_index = next(
        (i for i, item in enumerate(running)
         if isinstance(item, dict) and item.get("task_key") == task_key and item.get("attempt_id") == attempt_id),
        None,
    )
    if index is None or marker_index is None:
        raise ValueError("registered running stage attempt is unavailable for interruption recovery")
    token = json_pointer_token(task_key)
    return UPDATER.update_state(state_path, expected_revision, [
        {"op": "replace", "path": f"/tasks/{token}/attempts/{index}/status", "value": "interrupted"},
        {"op": "replace", "path": f"/tasks/{token}/status", "value": "interrupted"},
        {"op": "remove", "path": f"/running_tasks/{marker_index}"},
    ])


def verify_attempt(
    state_value: Path,
    stage: str,
    notice_round: int,
    attempt_id: str,
    *,
    require_ready: bool = True,
) -> dict:
    state_path, state = read_state(state_value)
    context = stage_context(state_path, state, stage, notice_round, attempt_id)
    tasks = state.get("tasks")
    task = tasks.get(context["task_key"]) if isinstance(tasks, dict) else None
    if (
        not isinstance(task, dict)
        or task.get("agent") != context["agent"]
        or task.get("reply_round_id") != context["round_id"]
        or task.get("selected_attempt") is not None
        or task.get("status") != "running"
    ):
        raise ValueError("stage agent is not registered as running")
    attempts = task.get("attempts")
    attempt = next(
        (item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id),
        None,
    ) if isinstance(attempts, list) else None
    if not isinstance(attempt, dict):
        raise ValueError("stage attempt is not registered as running")
    anchor_registered = stage == "amendment-review" and attempt.get("claim_anchor_file") is not None
    if stage == "amendment-review" and (require_ready or anchor_registered):
        anchor = f"{context['attempt_dir']}/claim_anchors.json"
        expected_inputs = [*context["input_files"], anchor]
        anchor_path = resolve_regular_file(state_path.parent, anchor, "registered claim_anchor_file")
        if (
            attempt.get("input_files") != expected_inputs
            or attempt.get("artifact_files") != [anchor]
            or attempt.get("claim_anchor_file") != anchor
            or not REPLY_VALIDATOR.valid_hash(attempt.get("claim_anchor_sha256"))
            or REPLY_VALIDATOR.sha256_file(anchor_path) != attempt.get("claim_anchor_sha256")
        ):
            raise ValueError("amendment-review claim anchor binding is invalid")
        context["input_files"] = expected_inputs
    required = {
        "status": "running",
        "attempt_dir": context["attempt_dir"],
        "output_file": context["output_file"],
        "input_files": context["input_files"],
    }
    if context["delivery_file"] is not None:
        required["delivery_file"] = context["delivery_file"]
    if any(attempt.get(key) != value for key, value in required.items()):
        raise ValueError("stage attempt is not registered as running")
    running = state.get("running_tasks")
    marker = next(
        (item for item in running if isinstance(item, dict) and item.get("task_key") == context["task_key"] and item.get("attempt_id") == attempt_id),
        None,
    ) if isinstance(running, list) else None
    marker_required = {**required, "agent": context["agent"]}
    marker_required.pop("delivery_file", None)
    if not isinstance(marker, dict) or any(marker.get(key) != value for key, value in marker_required.items()):
        raise ValueError("stage running marker is missing")
    path = state_path.parent
    for part in Path(context["attempt_dir"]).parts:
        path /= part
        if path.is_symlink():
            raise ValueError("registered attempt_dir has an untrusted symlink")
    if not path.is_dir():
        raise ValueError("registered attempt_dir is unavailable")
    context["attempt_dir_path"] = str(path)
    return context


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--notice-round", required=True, type=int)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--expected-revision", type=int)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true")
    mode.add_argument("--interrupt", action="store_true")
    args = parser.parse_args()
    try:
        if args.verify:
            if args.expected_revision is not None:
                raise ValueError("--verify does not accept --expected-revision")
            result = verify_attempt(args.state, args.stage, args.notice_round, args.attempt_id)
        elif args.interrupt:
            if args.expected_revision is None:
                raise ValueError("--interrupt requires --expected-revision")
            result = verify_attempt(
                args.state, args.stage, args.notice_round, args.attempt_id, require_ready=False
            )
            if result["revision"] != args.expected_revision:
                raise ValueError(f"expected revision {args.expected_revision}, found {result['revision']}")
            result["revision"] = mark_interrupted(
                args.state, args.expected_revision, result["task_key"], args.attempt_id
            )
            result["status"] = "interrupted"
        else:
            if args.expected_revision is None:
                raise ValueError("--expected-revision is required to start an attempt")
            result = start_attempt(
                args.state, args.expected_revision, args.stage, args.notice_round, args.attempt_id
            )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
