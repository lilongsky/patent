#!/usr/bin/env python3
"""Atomically register one Reply V1 review/writing attempt before an agent runs.

This is deliberately separate from ``start_reply_case_document_attempt.py``: the
case-document lifecycle has a role-specific import contract, while these reply
stages have a small ordered state machine.  Both use the same atomic workflow
state updater.
"""

from __future__ import annotations

import argparse
import hashlib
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
SECURITY_PATH = ROOT / "scripts" / "reply_security.py"
SECURITY_SPEC = importlib.util.spec_from_file_location("reply_stage_security", SECURITY_PATH)
assert SECURITY_SPEC and SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(SECURITY_SPEC)
SECURITY_SPEC.loader.exec_module(SECURITY)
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
STAGE_RE = re.compile(r"^(amendment-review|reply-review-precheck|reply-review|reply|reply-feature|reply-compare|reply-judge)$")
STAGE_TASK_RE = re.compile(r"^(amendment-review|reply-review-precheck|reply-review|reply):oa_(\d{2})$")
RECHECK_TASK_RE = re.compile(r"^reply-(feature|compare|judge):oa_(\d{2})(?::([A-Za-z0-9._:-]+))?$")

STAGE_AGENT = {
    "amendment-review": "amendment-review",
    "reply-review-precheck": "reply-review",
    "reply-review": "reply-review",
    "reply": "reply",
    "reply-feature": "feature",
    "reply-compare": "compare",
    "reply-judge": "judge",
}

STAGE_STATUS = {
    "amendment-review": "input_ready",
    "reply-review-precheck": "amendment_reviewed",
    "reply-review": "amendment_reviewed",
    "reply": "reply_reviewed",
    "reply-feature": "reply_prechecked",
    "reply-compare": "reply_prechecked",
    "reply-judge": "reply_prechecked",
}


def _unique_attempt(attempts: object, attempt_id: object, label: str) -> dict:
    matches = [
        item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id
    ] if isinstance(attempts, list) else []
    if len(matches) != 1:
        raise ValueError(f"{label} is missing or duplicated")
    return matches[0]


def json_pointer_token(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def read_state(value: Path, *, recover: bool = False) -> tuple[Path, dict]:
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
        payload, _mode = (
            UPDATER.read_recovered_state(path)
            if recover else UPDATER.read_state_readonly(path)
        )
        state = json.loads(payload.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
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


def create_attempt_dir(root: Path, relative: str, created: list[Path] | None = None) -> Path:
    try:
        return SECURITY.make_directory(root, relative, exist_ok=False, created=created)
    except FileExistsError as exc:
        raise OSError("attempt_dir already exists") from exc


def _first_error(errors: list[str], label: str) -> None:
    if errors:
        raise ValueError(f"{label}: {errors[0]}")


def _unique_file_sha256(path: Path, label: str) -> str:
    """Hash one unique regular file without reopening its path."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"{label} is unreadable") from exc
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError(f"{label} is not a unique regular file")
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        after = os.fstat(fd)
        identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_nlink)
        if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_nlink) != identity:
            raise ValueError(f"{label} changed while reading")
        try:
            current = os.stat(path, follow_symlinks=False)
        except OSError as exc:
            raise ValueError(f"{label} changed after reading") from exc
        if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
            raise ValueError(f"{label} is not a unique regular file")
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_nlink) != identity:
            raise ValueError(f"{label} changed after reading")
        return digest.hexdigest()
    except OSError as exc:
        raise ValueError(f"{label} is unreadable") from exc
    finally:
        os.close(fd)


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
    attempt = _unique_attempt(attempts, attempt_id, f"selected prior review {task_key} attempt")
    if not isinstance(attempt, dict) or attempt.get("status") not in {"completed", "late_completed"}:
        raise ValueError(f"selected prior review {task_key} is incomplete")
    relative = attempt.get("output_file")
    try:
        SECURITY.validate_root_selected_attempt(
            root,
            task_key,
            attempt_id,
            attempt.get("attempt_dir"),
            relative,
            label=f"selected prior review {task_key}",
        )
    except SECURITY.SecurityError as exc:
        raise ValueError(str(exc)) from exc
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
    if state.get("contract_version") == 7:
        # Root v7 evidence uses candidate identities rather than the legacy
        # OA literature table.  Preflight validates that graph; retain its
        # exact selected outputs as prior-review context with their hashes.
        for key, task in root_state["tasks"].items():
            if task.get("agent") not in {"feature", "compare", "judge"} or not task.get("selected_attempt"):
                continue
            relative = _selected_task_output(root, root_state, key)
            attempt = _unique_attempt(task.get("attempts"), task["selected_attempt"], "selected root review")
            if SECURITY.read_path(root / relative, "selected root review").digest != attempt.get("result_sha256"):
                raise ValueError("selected root review result hash changed")
            files.append(relative)
        return list(dict.fromkeys(files))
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


def _selected_prior_art_inputs(
    root: Path,
    state: dict,
    round_id: str | None = None,
    round_state: dict | None = None,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    if isinstance(round_id, str) and isinstance(round_state, dict):
        doc_ids = REPLY_VALIDATOR.selected_reply_prior_art_doc_ids(
            root, state, round_id, round_state, errors
        )
    else:
        doc_ids = REPLY_VALIDATOR.selected_prior_art_doc_ids(state, errors)
    selected = REPLY_VALIDATOR.selected_fetch_fulltexts(root, state, errors)
    if doc_ids:
        selected = {doc_id: value for doc_id, value in selected.items() if doc_id in doc_ids}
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


def _selected_recheck_route(
    root: Path, state: dict, round_id: str, round_state: dict, amendment: dict, amendment_file: str
) -> tuple[str, str]:
    """Validate the selected precheck and material task_info for recheck starts."""
    precheck, precheck_file = _selected_precheck_input(
        root, state, round_id, round_state, round_state["notice_round"]
    )
    errors: list[str] = []
    manifest, hashes = REPLY_VALIDATOR.validate_manifest(root, round_id, round_state, errors)
    if not isinstance(manifest, dict):
        _first_error(errors, "reply-review precheck prerequisite")
    amendment_path = resolve_regular_file(root, amendment_file, "selected amendment review")
    route = REPLY_VALIDATOR.validate_reply_precheck(
        root, precheck, root / precheck_file, amendment_path, amendment,
        round_id, round_state, hashes, errors,
    )
    _first_error(errors, "reply-review precheck prerequisite")
    if route not in {"reuse_feature_compare_rerun_judge", "rerun_feature_compare_judge"}:
        raise ValueError("reply-review precheck route does not start evidence recheck")
    task_info, task_info_path = REPLY_VALIDATOR.validate_material_task_info(
        root, round_id, round_state, amendment, errors, required=True
    )
    _first_error(errors, "evidence recheck task_info prerequisite")
    if not isinstance(task_info, dict) or task_info_path is None:
        raise ValueError("evidence recheck task_info prerequisite is unavailable")
    return route, str(task_info_path.relative_to(root))


def _selected_recheck_result(
    root: Path, state: dict, round_id: str, task_key: str, agent: str
) -> tuple[dict, str]:
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    attempts = task.get("attempts") if isinstance(task, dict) else None
    attempt_id = task.get("selected_attempt") if isinstance(task, dict) else None
    attempt = _unique_attempt(attempts, attempt_id, f"selected {agent} recheck {task_key} attempt")
    pointer = {
        "task_key": task_key,
        "attempt_id": attempt_id,
        "result_file": attempt.get("output_file") if isinstance(attempt, dict) else None,
        "result_sha256": attempt.get("result_sha256") if isinstance(attempt, dict) else None,
        "result_snapshot_file": attempt.get("result_snapshot_file") if isinstance(attempt, dict) else None,
    }
    errors: list[str] = []
    result, path = REPLY_VALIDATOR.selected_named_json(
        root, state, {"selected": pointer}, "selected", agent, task_key, round_id, errors
    )
    _first_error(errors, f"selected {agent} recheck prerequisite")
    if not isinstance(result, dict) or path is None:
        raise ValueError(f"selected {agent} recheck prerequisite is unavailable")
    return result, str(path.relative_to(root))


def _recheck_context(
    root: Path, state: dict, round_id: str, round_state: dict, stage: str, doc_id: str | None
) -> tuple[list[str], list[str], str]:
    amendment, amendment_file = _selected_json_input(
        root, state, round_state, "selected_amendment_review", "amendment-review", round_state["notice_round"]
    )
    route, task_info_file = _selected_recheck_route(
        root, state, round_id, round_state, amendment, amendment_file
    )
    _precheck, precheck_file = _selected_precheck_input(
        root, state, round_id, round_state, round_state["notice_round"]
    )
    errors: list[str] = []
    citation_binding = any(
        round_state.get(field) is not None
        for field in ("oa_citations_file", "oa_citations_sha256", "oa_citations_snapshot_file")
    )
    if citation_binding:
        citation_ids = REPLY_VALIDATOR.selected_reply_prior_art_doc_ids(
            root, state, round_id, round_state, errors
        )
        root_doc_ids = [
            item for item in (round_state.get("selected_evidence_recheck", {}).get("existing_doc_ids", []) if isinstance(round_state.get("selected_evidence_recheck"), dict) else [])
            if isinstance(item, str)
        ] or sorted(citation_ids)
        if set(root_doc_ids) != citation_ids:
            root_doc_ids = sorted(citation_ids)
    else:
        root_doc_ids = REPLY_VALIDATOR.selected_root_judge_doc_ids(root, state, errors)
        _first_error(errors, "selected root judge prerequisite")
    if not isinstance(root_doc_ids, list) or not root_doc_ids:
        raise ValueError("selected reply literature prerequisite has no literature")
    if stage in {"reply-feature", "reply-compare"} and route != "rerun_feature_compare_judge":
        raise ValueError(f"{stage} requires rerun_feature_compare_judge route")
    if stage == "reply-feature":
        return [task_info_file], root_doc_ids, route
    if stage == "reply-compare":
        if not isinstance(doc_id, str) or doc_id not in root_doc_ids:
            raise ValueError("reply-compare document is not selected by the root judge")
        _result, feature_file = _selected_recheck_result(
            root, state, round_id, f"reply-feature:oa_{round_state['notice_round']:02d}", "feature"
        )
        fetch_errors: list[str] = []
        fetches = REPLY_VALIDATOR.selected_fetch_fulltexts(root, state, fetch_errors)
        _first_error(fetch_errors, "selected fetch prerequisite")
        fetched = fetches.get(doc_id)
        if not isinstance(fetched, dict):
            raise ValueError("reply-compare selected fetch fulltext is unavailable")
        result_file = fetched.get("result_file")
        fulltext_file = fetched.get("file")
        if not isinstance(result_file, str) or not isinstance(fulltext_file, str):
            raise ValueError("reply-compare selected fetch artifact is incomplete")
        return [task_info_file, feature_file, result_file, fulltext_file], [doc_id], route
    feature_file = None
    compare_files: list[str] = []
    if route == "reuse_feature_compare_rerun_judge":
        root_errors: list[str] = []
        _feature, feature_path, _feature_hash = REPLY_VALIDATOR.selected_root_result(
            root,
            state,
            "feature",
            "feature",
            root_errors,
            require_snapshot=True,
        )
        compares = REPLY_VALIDATOR.selected_root_compares(
            root,
            state,
            root_doc_ids,
            root_errors,
            require_snapshot=True,
        )
        _first_error(root_errors, "selected root recheck prerequisite")
        if feature_path is not None:
            feature_file = str(feature_path.relative_to(root))
        compare_files = [str(path.relative_to(root)) for _result, path, _result_hash in compares]
    else:
        _result, feature_file = _selected_recheck_result(
            root, state, round_id, f"reply-feature:oa_{round_state['notice_round']:02d}", "feature"
        )
        for selected_doc_id in root_doc_ids:
            _result, compare_file = _selected_recheck_result(
                root, state, round_id,
                f"reply-compare:oa_{round_state['notice_round']:02d}:{selected_doc_id}", "compare",
            )
            compare_files.append(compare_file)
    if feature_file is None or len(compare_files) != len(root_doc_ids):
        raise ValueError("reply-judge selected recheck inputs are incomplete")
    input_files = [task_info_file, feature_file, *compare_files]
    if route == "reuse_feature_compare_rerun_judge":
        input_files.insert(1, amendment_file)
    if stage == "reply-judge":
        insert_at = 2 if route == "reuse_feature_compare_rerun_judge" else 1
        input_files.insert(insert_at, precheck_file)
    return list(dict.fromkeys(input_files)), root_doc_ids, route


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
    state_path: Path, state: dict, stage: str, notice_round: int, attempt_id: str,
    doc_id: str | None = None,
) -> dict:
    if not STAGE_RE.fullmatch(stage):
        raise ValueError("stage is invalid")
    if type(notice_round) is not int or not 0 < notice_round < 100:
        raise ValueError("notice_round must be 01-99")
    if not ATTEMPT_RE.fullmatch(attempt_id):
        raise ValueError("attempt_id must be attempt_NNN")
    if stage == "reply-compare":
        if not isinstance(doc_id, str):
            raise ValueError("reply-compare requires --doc-id")
        try:
            REPLY_VALIDATOR.recheck_task_key_fs(doc_id)
        except ValueError as exc:
            raise ValueError("reply-compare document id is invalid") from exc
    elif doc_id is not None:
        raise ValueError("--doc-id is only valid for reply-compare")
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
    full_review_handoff = round_state.get("full_review_handoff")
    full_review_files: list[str] = []
    if full_review_handoff is not None:
        spec = importlib.util.spec_from_file_location("reply_stage_full_review", ROOT / "scripts" / "resume_reply_full_review.py")
        assert spec and spec.loader
        handoff = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(handoff)
        _first_error(handoff.validate_frozen_handoff(root, full_review_handoff), "full-review handoff")
        full_review_files = [item["copy_path"] for item in full_review_handoff["inputs"]]
    task_key = f"{stage}:oa_{notice_round:02d}"
    attempt_dir = f"attempts/{stage.replace('-', '_')}_oa_{notice_round:02d}/{attempt_id}"
    if stage == "reply-compare":
        doc_id_fs = REPLY_VALIDATOR.recheck_task_key_fs(doc_id)
        task_key = f"reply-compare:oa_{notice_round:02d}:{doc_id}"
        attempt_dir = f"attempts/reply_compare_oa_{notice_round:02d}_{doc_id_fs}/{attempt_id}"
    input_files: list[str]
    evidence_doc_ids: list[str] = []
    prior_review_files: list[str] = []
    delivery_file: str | None = None
    recheck_route: str | None = None

    if stage == "amendment-review":
        if round_state.get("selected_amendment_review"):
            raise ValueError("amendment-review is already selected")
        input_files = list(_selected_case_document_inputs(root, state, round_id, round_state))
        prior_review_files = list(dict.fromkeys([*_selected_root_review_inputs(root, state), *full_review_files]))
        input_files.extend(prior_review_files)
        output_file = f"{attempt_dir}/result.json"
    elif stage in {"reply-review-precheck", "reply-review"}:
        amendment, amendment_file = _selected_json_input(
            root, state, round_state, "selected_amendment_review", "amendment-review", notice_round
        )
        gate = amendment.get("gate") if isinstance(amendment.get("gate"), dict) else {}
        if gate.get("status") not in {"proceed", "draft_only", "rerun_existing_evidence"}:
            raise ValueError("reply-review requires an actionable amendment gate")
        evidence_files, evidence_doc_ids = _selected_prior_art_inputs(
            root, state, round_id, round_state
        )
        case_files = list(_selected_case_document_inputs(root, state, round_id, round_state))
        root_review_files = list(dict.fromkeys([*_selected_root_review_inputs(root, state), *full_review_files]))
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
    elif stage == "reply":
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
    else:
        input_files, evidence_doc_ids, recheck_route = _recheck_context(
            root, state, round_id, round_state, stage, doc_id
        )
        output_file = f"{attempt_dir}/result.json"

    for index, relative in enumerate(input_files):
        resolve_regular_file(root, relative, f"selected input_files[{index}]")
    context = {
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
        "reply_semantic_contract_version": 1,
    }
    if full_review_handoff:
        context["full_review_handoff"] = full_review_handoff
    if stage == "reply":
        errors: list[str] = []
        judge = REPLY_VALIDATOR.validate_final_judge_consistency(root, state, round_id, round_state, review, errors)
        _first_error(errors, "reply legal conclusion prerequisite")
        if isinstance(judge, dict):
            context["required_legal_conclusions"] = REPLY_VALIDATOR.derive_reply_legal_projection(judge)
    if doc_id is not None:
        context["doc_id"] = doc_id
    if recheck_route is not None:
        context["recheck_route"] = recheck_route
        context["recheck_mode"] = (
            "judge_only" if recheck_route == "reuse_feature_compare_rerun_judge" else "full"
        )
    return context


def _restartable_task(task: object, context: dict, attempt_id: str) -> None:
    if not isinstance(task, dict):
        raise ValueError("existing stage task is invalid")
    if task.get("agent") != context["agent"] or task.get("reply_round_id") != context["round_id"]:
        raise ValueError("existing stage task identity is invalid")
    handoff = context.get("full_review_handoff")
    prior = handoff.get("prior_task_selections", {}).get(context["task_key"]) if isinstance(handoff, dict) else None
    prior_id = prior.get("attempt_id") if isinstance(prior, dict) else None
    if prior_id and task.get("selected_attempt") in {None, prior_id}:
        prior_matches = [item for item in task.get("attempts", []) if item.get("attempt_id") == prior_id]
        if len(prior_matches) != 1 or prior_matches[0].get("status") not in {"completed", "late_completed"}:
            raise ValueError("full-review prior selection is not a completed attempt")
        if any(prior_matches[0].get(field) != prior.get(field) for field in ("result_sha256", "output_file", "attempt_dir")):
            raise ValueError("full-review prior selection binding changed")
        for item in task.get("attempts", []):
            status = item.get("status")
            if status not in {"completed", "late_completed", "failed", "interrupted"}:
                raise ValueError("full-review restart has active attempts")
            if status in {"completed", "late_completed"} and item.get("attempt_id", "") > prior_id:
                raise ValueError("full-review restart cannot replace a newer completed result")
            if item.get("attempt_id") == attempt_id:
                raise ValueError("attempt_id is duplicate")
        return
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
    state_value: Path, expected_revision: int, stage: str, notice_round: int, attempt_id: str,
    doc_id: str | None = None,
) -> dict:
    state_path, state = read_state(state_value, recover=True)
    preflight_state(state_path)
    context = stage_context(state_path, state, stage, notice_round, attempt_id, doc_id)
    if context["revision"] != expected_revision:
        raise ValueError(f"expected revision {expected_revision}, found {context['revision']}")
    root = state_path.parent
    registered: dict[str, object] = {}
    created_relatives: list[Path] = []

    def build_operations(locked_state: dict) -> list[dict]:
        fresh = stage_context(state_path, locked_state, stage, notice_round, attempt_id, doc_id)
        if fresh["revision"] != expected_revision:
            raise ValueError(f"expected revision {expected_revision}, found {fresh['revision']}")
        tasks = locked_state.get("tasks")
        running = locked_state.get("running_tasks")
        if not isinstance(tasks, dict) or not isinstance(running, list) or any(not isinstance(item, dict) for item in running):
            raise ValueError("state tasks/running_tasks are invalid")
        task = tasks.get(fresh["task_key"])
        next_attempt = _next_attempt_id(task)
        if next_attempt != attempt_id:
            raise ValueError(f"attempt_id must be next safe id {next_attempt}")
        attempt = {
            "attempt_id": attempt_id,
            "status": "running",
            "attempt_dir": fresh["attempt_dir"],
            "output_file": fresh["output_file"],
            "input_files": fresh["input_files"],
            "artifact_files": [],
            "reply_semantic_contract_version": fresh["reply_semantic_contract_version"],
        }
        if fresh["delivery_file"] is not None:
            attempt["delivery_file"] = fresh["delivery_file"]
        running_record = {
            "task_key": fresh["task_key"],
            "agent": fresh["agent"],
            "attempt_id": attempt_id,
            "attempt_dir": fresh["attempt_dir"],
            "output_file": fresh["output_file"],
            "input_files": fresh["input_files"],
            "status": "running",
            "reply_semantic_contract_version": fresh["reply_semantic_contract_version"],
        }
        task_token = json_pointer_token(fresh["task_key"])
        if task is None:
            operations = [{
                "op": "add", "path": f"/tasks/{task_token}", "value": {
                    "agent": fresh["agent"], "reply_round_id": fresh["round_id"],
                    "status": "running", "attempts": [attempt],
                },
            }]
        else:
            _restartable_task(task, fresh, attempt_id)
            operations = [
                {"op": "add", "path": f"/tasks/{task_token}/attempts/-", "value": attempt},
                {"op": "replace", "path": f"/tasks/{task_token}/status", "value": "running"},
            ]
            if task.get("selected_attempt") is not None:
                operations.append({"op": "replace", "path": f"/tasks/{task_token}/selected_attempt", "value": None})
        if any(item.get("task_key") == fresh["task_key"] for item in running):
            raise ValueError("stage task already has a running marker")
        operations.append({"op": "add", "path": "/running_tasks/-", "value": running_record})
        create_attempt_dir(root, fresh["attempt_dir"], created_relatives)
        registered.update(fresh)
        registered["attempt_dir_path"] = str(root / fresh["attempt_dir"])
        return operations

    committed = False
    try:
        revision = UPDATER.update_state_checked(state_path, expected_revision, build_operations)
        committed = True
    finally:
        if not committed:
            for relative in reversed(created_relatives):
                try:
                    SECURITY.remove_directory(root, relative, "attempt directory")
                except (OSError, SECURITY.SecurityError):
                    pass
    context = dict(registered)
    context["revision"] = revision
    return context


def bind_claim_anchor(
    state_value: Path, expected_revision: int, notice_round: int, attempt_id: str
) -> dict:
    """Bind the coordinator-generated claim anchor to one running amendment attempt."""
    state_path, _state = read_state(state_value, recover=True)
    if type(expected_revision) is not int:
        raise ValueError("expected revision must be an integer")
    if type(notice_round) is not int or not 0 < notice_round < 100:
        raise ValueError("notice_round must be 01-99")
    if not ATTEMPT_RE.fullmatch(attempt_id):
        raise ValueError("attempt_id must be attempt_NNN")
    root = state_path.parent
    task_key = f"amendment-review:oa_{notice_round:02d}"
    task_token = json_pointer_token(task_key)
    registered: dict[str, object] = {}

    def build_operations(state: dict) -> list[dict]:
        tasks = state.get("tasks")
        running = state.get("running_tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) else None
        if (
            not isinstance(task, dict)
            or task.get("agent") != "amendment-review"
            or task.get("reply_round_id") != f"oa_{notice_round:02d}_reply"
            or task.get("status") != "running"
            or task.get("selected_attempt") is not None
        ):
            raise ValueError("amendment-review task is not registered as running")
        attempts = task.get("attempts")
        if not isinstance(attempts, list):
            raise ValueError("amendment-review task has no attempts array")
        matches = [
            (index, item) for index, item in enumerate(attempts)
            if isinstance(item, dict) and item.get("attempt_id") == attempt_id
        ]
        if len(matches) != 1:
            raise ValueError("amendment-review attempt is not unique")
        attempt_index, attempt = matches[0]
        if attempt.get("status") != "running":
            raise ValueError("amendment-review attempt is not running")
        if any(
            index != attempt_index and isinstance(item, dict) and item.get("status") == "running"
            for index, item in enumerate(attempts)
        ):
            raise ValueError("amendment-review has multiple running attempts")
        expected_attempt_dir = f"attempts/amendment_review_oa_{notice_round:02d}/{attempt_id}"
        expected_output = f"{expected_attempt_dir}/result.json"
        if (
            attempt.get("attempt_dir") != expected_attempt_dir
            or attempt.get("output_file") != expected_output
        ):
            raise ValueError("amendment-review attempt path is not exact")
        if not isinstance(running, list):
            raise ValueError("running_tasks is invalid")
        if any(not isinstance(item, dict) for item in running):
            raise ValueError("running_tasks is malformed")
        marker_matches = [
            (index, item) for index, item in enumerate(running)
            if isinstance(item, dict)
            and item.get("task_key") == task_key
            and item.get("attempt_id") == attempt_id
        ]
        if len(marker_matches) != 1:
            raise ValueError("amendment-review running marker is not unique")
        marker_index, marker = marker_matches[0]
        if (
            marker.get("agent") != "amendment-review"
            or marker.get("attempt_dir") != expected_attempt_dir
            or marker.get("output_file") != expected_output
            or marker.get("status") != "running"
        ):
            raise ValueError("amendment-review running marker identity is invalid")

        input_files = attempt.get("input_files")
        artifact_files = attempt.get("artifact_files")
        marker_input_files = marker.get("input_files")
        if (
            not isinstance(input_files, list)
            or not isinstance(artifact_files, list)
            or not isinstance(marker_input_files, list)
            or marker_input_files != input_files
            or any(not isinstance(path, str) or not path for path in input_files + artifact_files)
            or len(input_files) != len(set(input_files))
            or len(artifact_files) != len(set(artifact_files))
        ):
            raise ValueError("amendment-review input/artifact shape is invalid")
        anchor_file = f"{expected_attempt_dir}/claim_anchors.json"
        if (
            anchor_file in input_files
            or anchor_file in artifact_files
            or any(field in attempt for field in ("claim_anchor_file", "claim_anchor_sha256"))
        ):
            raise ValueError("claim anchor is already registered")
        for index, relative in enumerate(input_files + artifact_files):
            resolve_regular_file(root, relative, f"amendment-review metadata[{index}]")
        anchor_path = resolve_regular_file(root, anchor_file, "claim_anchors.json")
        anchor_sha = _unique_file_sha256(anchor_path, "claim_anchors.json")
        registered.update({
            "task_key": task_key,
            "attempt_id": attempt_id,
            "claim_anchor_file": anchor_file,
            "claim_anchor_sha256": anchor_sha,
        })
        return [
            {"op": "add", "path": f"/tasks/{task_token}/attempts/{attempt_index}/input_files/-", "value": anchor_file},
            {"op": "add", "path": f"/tasks/{task_token}/attempts/{attempt_index}/artifact_files/-", "value": anchor_file},
            {"op": "add", "path": f"/tasks/{task_token}/attempts/{attempt_index}/claim_anchor_file", "value": anchor_file},
            {"op": "add", "path": f"/tasks/{task_token}/attempts/{attempt_index}/claim_anchor_sha256", "value": anchor_sha},
            {"op": "add", "path": f"/running_tasks/{marker_index}/input_files/-", "value": anchor_file},
        ]

    revision = UPDATER.update_state_checked(state_path, expected_revision, build_operations)
    registered["revision"] = revision
    return registered


def _task_stage_identity(task_key: str) -> tuple[str, str, str | None, str] | None:
    match = STAGE_TASK_RE.fullmatch(task_key)
    if match:
        stage, number = match.groups()
        return stage, number, None, STAGE_AGENT[stage]
    match = RECHECK_TASK_RE.fullmatch(task_key)
    if match:
        kind, number, doc_id = match.groups()
        if (kind == "compare") != bool(doc_id):
            return None
        return f"reply-{kind}", number, doc_id, kind
    return None


def mark_interrupted(state_path: Path, expected_revision: int, task_key: str, attempt_id: str) -> int:
    def build_operations(state: dict) -> list[dict]:
        identity = _task_stage_identity(task_key)
        tasks = state.get("tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) else None
        if identity is None:
            raise ValueError("registered running stage task is unavailable for interruption recovery")
        stage, number, _doc_id, agent = identity
        if (
            not isinstance(task, dict)
            or task.get("agent") != agent
            or task.get("reply_round_id") != f"oa_{number}_reply"
            or task.get("selected_attempt") is not None
            or task.get("status") != "running"
        ):
            raise ValueError("registered running stage task is unavailable for interruption recovery")
        attempts = task.get("attempts")
        running = state.get("running_tasks")
        if not isinstance(attempts, list) or not isinstance(running, list):
            raise ValueError("registered running stage task is malformed")
        indexes = [
            i for i, item in enumerate(attempts)
            if isinstance(item, dict) and item.get("attempt_id") == attempt_id and item.get("status") == "running"
        ]
        marker_indexes = [
            i for i, item in enumerate(running)
            if isinstance(item, dict) and item.get("task_key") == task_key
        ]
        if (
            len(indexes) != 1
            or len(marker_indexes) != 1
            or any(
                i != indexes[0] and isinstance(item, dict) and item.get("status") == "running"
                for i, item in enumerate(attempts)
            )
        ):
            raise ValueError("registered running stage attempt is unavailable for interruption recovery")
        attempt = attempts[indexes[0]]
        marker = running[marker_indexes[0]]
        if marker.get("attempt_id") != attempt_id or marker.get("status") != "running":
            raise ValueError("registered running stage marker is inconsistent")
        for field in ("agent", "attempt_dir", "output_file", "input_files"):
            if marker.get(field) != (agent if field == "agent" else attempt.get(field)):
                raise ValueError("registered running stage marker is inconsistent")
        if any(
            field in record
            for record in (attempt, marker)
            for field in UPDATER.RUNTIME_BINDING_FIELDS
        ):
            raise ValueError("bound runtime must use update_workflow_state.py --terminalize-runtime")
        if UPDATER.RECOVERY_MARKER_FIELD in attempt:
            raise ValueError("registered running stage attempt already has a recovery marker")
        token = json_pointer_token(task_key)
        return [
            {"op": "replace", "path": f"/tasks/{token}/attempts/{indexes[0]}/status", "value": "interrupted"},
            {"op": "replace", "path": f"/tasks/{token}/status", "value": "interrupted"},
            {
                "op": "add",
                "path": f"/tasks/{token}/attempts/{indexes[0]}/{UPDATER.RECOVERY_MARKER_FIELD}",
                "value": json.loads(json.dumps(marker, ensure_ascii=False)),
            },
            {"op": "remove", "path": f"/running_tasks/{marker_indexes[0]}"},
        ]

    return UPDATER.update_state_checked(
        state_path,
        expected_revision,
        build_operations,
        _allow_unbound_prelaunch_interrupt=(task_key, attempt_id, "interrupted"),
    )


def verify_attempt(
    state_value: Path,
    stage: str,
    notice_round: int,
    attempt_id: str,
    doc_id: str | None = None,
    *,
    require_ready: bool = True,
) -> dict:
    state_path, state = read_state(state_value)
    context = stage_context(state_path, state, stage, notice_round, attempt_id, doc_id)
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
    attempt = _unique_attempt(attempts, attempt_id, "stage attempt")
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
            or _unique_file_sha256(anchor_path, "registered claim_anchor_file") != attempt.get("claim_anchor_sha256")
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
    markers = [
        item for item in running
        if isinstance(item, dict) and item.get("task_key") == context["task_key"] and item.get("attempt_id") == attempt_id
    ] if isinstance(running, list) else []
    marker = markers[0] if len(markers) == 1 else None
    marker_required = {**required, "agent": context["agent"]}
    marker_required.pop("delivery_file", None)
    if not isinstance(marker, dict) or any(marker.get(key) != value for key, value in marker_required.items()):
        raise ValueError("stage running marker is missing")
    path = state_path.parent
    for part in Path(context["attempt_dir"]).parts:
        path /= part
        if path.is_symlink():
            raise ValueError("registered attempt_dir has an untrusted symlink")
    if not path.is_dir() and require_ready:
        raise ValueError("registered attempt_dir is unavailable")
    if path.is_dir():
        context["attempt_dir_path"] = str(path)
    return context


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--notice-round", required=True, type=int)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--doc-id")
    parser.add_argument("--expected-revision", type=int)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true")
    mode.add_argument("--interrupt", action="store_true")
    mode.add_argument("--bind-claim-anchor", action="store_true")
    args = parser.parse_args()
    try:
        if args.verify:
            if args.expected_revision is not None:
                raise ValueError("--verify does not accept --expected-revision")
            result = verify_attempt(
                args.state, args.stage, args.notice_round, args.attempt_id, doc_id=args.doc_id
            )
        elif args.interrupt:
            if args.expected_revision is None:
                raise ValueError("--interrupt requires --expected-revision")
            result = verify_attempt(
                args.state, args.stage, args.notice_round, args.attempt_id,
                doc_id=args.doc_id, require_ready=False,
            )
            if result["revision"] != args.expected_revision:
                raise ValueError(f"expected revision {args.expected_revision}, found {result['revision']}")
            result["revision"] = mark_interrupted(
                args.state, args.expected_revision, result["task_key"], args.attempt_id
            )
            result["status"] = "interrupted"
        elif args.bind_claim_anchor:
            if args.stage != "amendment-review" or args.doc_id is not None:
                raise ValueError("--bind-claim-anchor only supports amendment-review")
            if args.expected_revision is None:
                raise ValueError("--bind-claim-anchor requires --expected-revision")
            result = bind_claim_anchor(
                args.state, args.expected_revision, args.notice_round, args.attempt_id
            )
        else:
            if args.expected_revision is None:
                raise ValueError("--expected-revision is required to start an attempt")
            result = start_attempt(
                args.state, args.expected_revision, args.stage, args.notice_round,
                args.attempt_id, args.doc_id,
            )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
