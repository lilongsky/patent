#!/usr/bin/env python3
"""Prepare a report manifest bound to the workflow's selected Judge.

The coordinator owns this artifact.  The helper reads workflow state and
selected upstream outputs, normalizes the Judge binding, and writes only the
new report attempt's local ``report.json``.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping


ATTEMPT_RE = re.compile(r"^attempt_\d{3}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SUMMARY_FIELDS = (
    "claims_allowable",
    "rejection_type",
    "novelty_conclusion",
    "inventive_step_conclusion",
)
PROVISIONAL_STATUSES = {"provisional", "indeterminate", "insufficient_coverage"}


SUGGESTIONS_PATH = Path(__file__).with_name("report_search_suggestions.py")
SUGGESTIONS_SPEC = importlib.util.spec_from_file_location("report_search_suggestions", SUGGESTIONS_PATH)
assert SUGGESTIONS_SPEC and SUGGESTIONS_SPEC.loader
SUGGESTIONS = importlib.util.module_from_spec(SUGGESTIONS_SPEC)
SUGGESTIONS_SPEC.loader.exec_module(SUGGESTIONS)
ROOT = Path(__file__).resolve().parents[1]
HISTORY_SPEC = importlib.util.spec_from_file_location(
    "prepare_report_manifest_web_history", ROOT / "scripts" / "web_history_contract.py"
)
assert HISTORY_SPEC and HISTORY_SPEC.loader
WEB_HISTORY = importlib.util.module_from_spec(HISTORY_SPEC)
HISTORY_SPEC.loader.exec_module(WEB_HISTORY)
V7_SPEC = importlib.util.spec_from_file_location("report_manifest_v7", ROOT / "scripts" / "workflow_v7.py")
assert V7_SPEC and V7_SPEC.loader
V7 = importlib.util.module_from_spec(V7_SPEC)
V7_SPEC.loader.exec_module(V7)


class ManifestError(ValueError):
    """Raised when a report manifest cannot be prepared safely."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_json(value: object) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"{label} is unreadable: {exc}") from exc
    if not isinstance(value, dict):
        raise ManifestError(f"{label} must be a JSON object")
    return value


def _validate_workspace_root(value: Path) -> Path:
    try:
        root = value.resolve(strict=True)
    except OSError as exc:
        raise ManifestError(f"workspace_root is unreadable: {exc}") from exc
    if not root.is_dir():
        raise ManifestError("workspace_root must be a directory")
    state = root / "workflow_state.json"
    if state.is_symlink() or not state.is_file():
        raise ManifestError("workspace_root must contain a regular workflow_state.json")
    return root


def _safe_path(root: Path, value: object, label: str, *, require_file: bool = False) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"{label} must be a non-empty task-relative path")
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts or relative == Path("."):
        raise ManifestError(f"{label} must stay within workspace_root")
    current = root
    for component in relative.parts:
        current /= component
        if current.is_symlink():
            raise ManifestError(f"{label} contains an untrusted symlink")
    try:
        current.resolve(strict=False).relative_to(root)
    except ValueError as exc:
        raise ManifestError(f"{label} escapes workspace_root") from exc
    if require_file and (current.is_symlink() or not current.is_file()):
        raise ManifestError(f"{label} must be a regular file")
    return current


def _relative(root: Path, path: Path, label: str) -> str:
    try:
        return str(path.resolve(strict=False).relative_to(root))
    except ValueError as exc:
        raise ManifestError(f"{label} escapes workspace_root") from exc


def _load_state(root: Path) -> dict[str, Any]:
    return _read_json(root / "workflow_state.json", "workflow_state.json")


def _attempt_by_id(task: Mapping[str, Any], attempt_id: str, label: str) -> dict[str, Any]:
    attempts = task.get("attempts")
    if not isinstance(attempts, list):
        raise ManifestError(f"{label}.attempts must be an array")
    matches = [item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id]
    if len(matches) != 1:
        raise ManifestError(f"{label} must contain exactly one attempt {attempt_id!r}")
    return matches[0]


def _validate_report_attempt(
    state: Mapping[str, Any],
    attempt_id: str,
    attempt_dir: str,
    *,
    require_running: bool,
) -> dict[str, Any]:
    """Return the registered report attempt and, for writes, its live marker."""
    if not isinstance(attempt_id, str) or not ATTEMPT_RE.fullmatch(attempt_id):
        raise ManifestError("report attempt_id must match attempt_NNN")
    expected_dir = f"attempts/report/{attempt_id}"
    if attempt_dir != expected_dir:
        raise ManifestError("report attempt_dir must match the registered attempt namespace")
    tasks = state.get("tasks")
    report_task = tasks.get("report") if isinstance(tasks, dict) else None
    if not isinstance(report_task, dict) or report_task.get("agent") != "report":
        raise ManifestError("workflow_state.tasks.report is required")
    attempt = _attempt_by_id(report_task, attempt_id, "task 'report'")
    if attempt.get("attempt_dir") != expected_dir:
        raise ManifestError("report attempt_dir does not match its registered attempt")
    if not require_running:
        return attempt
    if report_task.get("status") != "running" or report_task.get("selected_attempt") is not None:
        raise ManifestError("report task must be an unselected running task")
    if attempt.get("status") != "running":
        raise ManifestError("report attempt must be running")
    expected_output = f"{expected_dir}/report.md"
    if attempt.get("output_file") != expected_output:
        raise ManifestError("report running attempt output_file is not its attempt-local report.md")
    input_files = attempt.get("input_files")
    if not isinstance(input_files, list):
        raise ManifestError("report running attempt input_files must be an array")
    running = state.get("running_tasks")
    if not isinstance(running, list):
        raise ManifestError("workflow_state.running_tasks is required")
    markers = [
        marker for marker in running
        if isinstance(marker, dict)
        and marker.get("task_key") == "report"
        and marker.get("attempt_id") == attempt_id
    ]
    if len(markers) != 1:
        raise ManifestError("report running attempt requires exactly one matching running_tasks marker")
    marker = markers[0]
    if (
        marker.get("status") != "running"
        or marker.get("agent") != "report"
        or marker.get("attempt_dir") != expected_dir
        or marker.get("output_file") != expected_output
        or marker.get("input_files") != input_files
    ):
        raise ManifestError("report running_tasks marker does not match its attempt")
    return attempt


def _validate_attempt_output(
    root: Path,
    task_key: str,
    task: Mapping[str, Any],
    *,
    expected_agent: str,
) -> tuple[dict[str, Any], Path, str, str]:
    selected = task.get("selected_attempt")
    if not isinstance(selected, str) or not ATTEMPT_RE.fullmatch(selected):
        raise ManifestError(f"{task_key} selected_attempt is invalid")
    if task.get("agent") != expected_agent:
        raise ManifestError(f"{task_key} is not an {expected_agent} task")
    attempt = _attempt_by_id(task, selected, f"task {task_key!r}")
    if attempt.get("status") not in {"completed", "late_completed"}:
        raise ManifestError(f"{task_key}/{selected} is not completed")
    attempt_dir = attempt.get("attempt_dir")
    expected_dir = f"attempts/{task_key}/{selected}"
    if task_key.startswith("compare_"):
        if not isinstance(attempt_dir, str) or not re.fullmatch(
            rf"attempts/compare_[^/]+/{re.escape(selected)}", attempt_dir
        ):
            raise ManifestError(f"{task_key}/{selected} attempt_dir is not its immutable namespace")
        expected_dir = attempt_dir
    if attempt_dir != expected_dir or attempt.get("output_file") != f"{expected_dir}/result.json":
        raise ManifestError(f"{task_key}/{selected} output is not its immutable attempt result.json")
    result_hash = attempt.get("result_sha256")
    if not isinstance(result_hash, str) or not SHA256_RE.fullmatch(result_hash):
        raise ManifestError(f"{task_key}/{selected} result_sha256 is required")
    output_file = attempt["output_file"]
    output_path = _safe_path(root, output_file, f"{task_key}/{selected} output", require_file=True)
    actual_hash = sha256_file(output_path)
    if actual_hash != result_hash:
        raise ManifestError(f"{task_key}/{selected} result_sha256 does not match output bytes")
    result = _read_json(output_path, f"{task_key}/{selected} result")
    if result.get("task_key") != task_key or result.get("attempt_id") != selected:
        raise ManifestError(f"{task_key}/{selected} result identity does not match state")
    return result, output_path, output_file, actual_hash


def _selected_judge(root: Path, state: Mapping[str, Any]) -> tuple[dict[str, Any], Path, str, str, dict[str, Any]]:
    tasks = state.get("tasks")
    judge_task = tasks.get("judge") if isinstance(tasks, dict) else None
    if not isinstance(judge_task, dict) or judge_task.get("status") != "completed":
        raise ManifestError("workflow_state.tasks.judge must be a completed task")
    judge, path, relative, digest = _validate_attempt_output(root, "judge", judge_task, expected_agent="judge")
    return judge, path, relative, digest, judge_task


def _validate_selected_judge_provenance(
    root: Path,
    state: Mapping[str, Any],
    judge: Mapping[str, Any],
) -> tuple[dict[str, Any], list[tuple[dict[str, Any], str, str]]]:
    """Check the selected Judge's task-info, Feature, and Compare bindings."""
    task_info_path = _safe_path(root, "task_info.json", "task_info", require_file=True)
    task_info = _read_json(task_info_path, "task_info.json")
    publication = task_info.get("publication_number")
    if not isinstance(publication, str) or not publication:
        raise ManifestError("task_info.publication_number is required")
    if isinstance(state.get("task_id"), str) and state["task_id"] != publication:
        raise ManifestError("workflow_state.task_id does not match task_info.publication_number")
    # judge.root binds the canonical publication identity through task_id;
    # publication_number is optional at the result layer.
    judge_publication = judge.get("publication_number", judge.get("task_id"))
    if judge.get("task_id") != publication or judge_publication != publication:
        raise ManifestError("selected Judge identity does not match task_info.publication_number")
    if (
        judge.get("task_info_file") != "task_info.json"
        or judge.get("task_info_sha256") != sha256_file(task_info_path)
        or judge.get("claims_sha256") != sha256_json(task_info.get("claims"))
    ):
        raise ManifestError("selected Judge task_info/claims provenance does not match task_info.json")
    if state.get("prior_art_cutoff_date") is not None and judge.get("prior_art_cutoff_date") != state["prior_art_cutoff_date"]:
        raise ManifestError("selected Judge prior_art_cutoff_date does not match workflow state")

    tasks = state.get("tasks")
    feature_task = tasks.get("feature") if isinstance(tasks, dict) else None
    if not isinstance(feature_task, dict):
        raise ManifestError("workflow_state.tasks.feature is required")
    feature, _path, feature_file, feature_hash = _validate_attempt_output(
        root, "feature", feature_task, expected_agent="feature"
    )
    if (
        judge.get("feature_result_file") != feature_file
        or judge.get("feature_result_sha256") != feature_hash
        or feature.get("retrieval_contract_version") != 3
        or feature.get("feature_scope") != "claim_only"
    ):
        raise ManifestError("selected Judge Feature provenance is not the selected v3 claim_only result")

    compares: list[tuple[dict[str, Any], str, str]] = []
    for task_key, task in tasks.items() if isinstance(tasks, dict) else []:
        if (
            not isinstance(task_key, str)
            or not isinstance(task, dict)
            or task.get("agent") != "compare"
            or task.get("reply_round_id") is not None
            or task_key.startswith("reply-")
            or task.get("selected_attempt") is None
        ):
            continue
        compare, _path, compare_file, compare_hash = _validate_attempt_output(
            root, task_key, task, expected_agent="compare"
        )
        compares.append((compare, compare_file, compare_hash))
    compare_files = [item[1] for item in compares]
    compare_hashes = [item[2] for item in compares]
    if judge.get("compare_result_files") != compare_files or judge.get("compare_result_sha256s") != compare_hashes:
        raise ManifestError("selected Judge Compare provenance does not match selected Compare outputs")
    # New duplicate-aware Judges preserve every occurrence and explicitly bind
    # the selected analytical matrix; old unique-document Judges remain readable.
    analysis_compares = compares
    if judge.get("contract_version") == 7 or "compare_document_groups" in judge:
        spec = importlib.util.spec_from_file_location("report_manifest_identity_validator", ROOT / "scripts" / "validate_workflow_contract.py")
        assert spec and spec.loader
        validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validator)
        errors: list[str] = []
        groups = validator.selected_compare_document_groups(root, state, compares, errors)
        analysis_compares = validator.validate_compare_identity_resolution(judge, compares, groups, errors, "selected Judge")
        if errors:
            raise ManifestError("selected Judge document identity is invalid: " + "; ".join(errors))
    return task_info, analysis_compares


def _validate_manifest_entries(root: Path, value: object, label: str) -> list[dict[str, str]]:
    if not isinstance(value, list) or not value:
        raise ManifestError(f"{label} must be a non-empty array")
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise ManifestError(f"{label}[{index}] must be an object")
        path_value, digest = entry.get("path"), entry.get("sha256")
        if not isinstance(path_value, str) or not path_value:
            raise ManifestError(f"{label}[{index}].path is required")
        if path_value in seen:
            raise ManifestError(f"{label}[{index}] duplicates {path_value!r}")
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            raise ManifestError(f"{label}[{index}].sha256 is required")
        path = _safe_path(root, path_value, f"{label}[{index}]", require_file=True)
        if sha256_file(path) != digest:
            raise ManifestError(f"{label}[{index}] SHA-256 does not match file bytes")
        seen.add(path_value)
        normalized.append({"path": path_value, "sha256": digest})
    return normalized


def _authoritative_summary(judge: Mapping[str, Any]) -> dict[str, Any]:
    missing = [field for field in SUMMARY_FIELDS if field not in judge]
    if missing:
        raise ManifestError(f"selected Judge summary is missing {', '.join(missing)}")
    for field in SUMMARY_FIELDS[1:]:
        if field == "rejection_type" and judge[field] is None:
            # A provisional/indeterminate Judge is allowed to leave the
            # case-level rejection type unresolved.  Preserve that
            # authoritative null instead of manufacturing ``none``.
            if not (
                judge.get("legal_conclusion_ready") is False
                and judge.get("conclusion_status") in PROVISIONAL_STATUSES
            ):
                raise ManifestError("selected Judge null rejection_type is not a declared provisional conclusion")
            continue
        if not isinstance(judge[field], str) or not judge[field].strip():
            raise ManifestError(f"selected Judge {field} must be a non-empty value")
    claims_allowable = judge["claims_allowable"]
    if claims_allowable is not None and type(claims_allowable) is not bool:
        raise ManifestError("selected Judge claims_allowable must be boolean or null")
    if claims_allowable is None and not (
        judge.get("legal_conclusion_ready") is False
        and judge.get("conclusion_status") in PROVISIONAL_STATUSES
    ):
        raise ManifestError("selected Judge null claims_allowable is not a declared provisional conclusion")
    return {field: judge[field] for field in SUMMARY_FIELDS}


def _merge_authoritative_binding(
    manifest: dict[str, Any],
    *,
    selected_judge: dict[str, str],
    judge_summary: dict[str, Any],
) -> None:
    existing_pointer = manifest.get("selected_judge")
    if existing_pointer is not None:
        if not isinstance(existing_pointer, dict):
            raise ManifestError("report selected_judge must be an object")
        for field in ("path", "sha256"):
            if field in existing_pointer:
                if existing_pointer[field] is None:
                    raise ManifestError(f"report selected_judge.{field} is null")
                if existing_pointer[field] != selected_judge[field]:
                    raise ManifestError(f"report selected_judge.{field} is stale")
    existing_summary = manifest.get("judge_summary")
    if existing_summary is not None and not isinstance(existing_summary, dict):
        raise ManifestError("report judge_summary must be an object")
    if isinstance(existing_summary, dict):
        for field, authoritative in judge_summary.items():
            if field in existing_summary and existing_summary[field] is not None and existing_summary[field] != authoritative:
                raise ManifestError(f"report judge_summary.{field} is stale")
    manifest["selected_judge"] = dict(selected_judge)
    manifest["judge_summary"] = dict(judge_summary)


def build_manifest(
    workspace_root: Path,
    attempt_id: str,
    *,
    attempt_dir: str | None = None,
    base_manifest: Mapping[str, Any] | None = None,
    state: Mapping[str, Any] | None = None,
    allow_pending_follow_up: bool = False,
) -> dict[str, Any]:
    """Build a new manifest from a supplied existing report manifest."""
    root = _validate_workspace_root(workspace_root)
    if not isinstance(attempt_id, str) or not ATTEMPT_RE.fullmatch(attempt_id):
        raise ManifestError("report attempt_id must match attempt_NNN")
    expected_dir = f"attempts/report/{attempt_id}"
    attempt_dir_value = attempt_dir or expected_dir
    if attempt_dir_value != expected_dir:
        raise ManifestError("report attempt_dir must be attempts/report/<attempt_id>")
    destination_dir = _safe_path(root, attempt_dir_value, "report attempt_dir")
    if not destination_dir.is_dir() or destination_dir.is_symlink():
        raise ManifestError("report attempt_dir must already be an ordinary directory")
    if base_manifest is None:
        raise ManifestError("base report manifest is required")
    if not isinstance(base_manifest, Mapping):
        raise ManifestError("base report manifest must be an object")

    workflow_state = state if state is not None else _load_state(root)
    judge, _path, judge_file, judge_hash, _task = _selected_judge(root, workflow_state)
    task_info, compare_records = _validate_selected_judge_provenance(root, workflow_state, judge)
    # Re-read the already selected/validated Feature only to obtain the
    # authoritative F-ID universe used by the follow-up target gate.  The
    # actual Feature/Compare provenance checks remain centralized above.
    tasks = workflow_state.get("tasks")
    feature_task = tasks.get("feature") if isinstance(tasks, dict) else None
    feature_ids: list[str] = []
    feature_records: list[dict[str, Any]] = []
    if isinstance(feature_task, dict):
        feature, _feature_path, _feature_file, _feature_hash = _validate_attempt_output(
            root, "feature", feature_task, expected_agent="feature"
        )
        feature_items = feature.get("atomic_features")
        if isinstance(feature_items, list):
            feature_records = [item for item in feature_items if isinstance(item, dict)]
            feature_ids = [
                item["id"]
                for item in feature_items
                if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
            ]
    manifest: dict[str, Any] = copy.deepcopy(dict(base_manifest))
    # Version 2 identifies manifests produced after the follow-up-search
    # contract was introduced.  A previous schema-1 retry base is upgraded
    # in the new attempt; historical completed artifacts remain readable.
    manifest["schema_version"] = max(
        manifest.get("schema_version", 1) if isinstance(manifest.get("schema_version", 1), int) else 1,
        2,
    )
    manifest.setdefault("contract_version", workflow_state.get("contract_version", 5))
    manifest.setdefault("task_id", task_info.get("task_id", workflow_state.get("task_id")))
    manifest.setdefault("publication_number", task_info.get("publication_number"))
    manifest.setdefault("failed_paper_fulltexts", [])
    if "selected_evidence_manifest" not in manifest:
        manifest["selected_evidence_manifest"] = copy.deepcopy(judge.get("input_manifest") or judge.get("evidence_manifest"))
    evidence_entries = manifest.get("selected_evidence_manifest")
    if not isinstance(evidence_entries, list):
        raise ManifestError("selected_evidence_manifest must be an array")
    selected_judge_entry = {"path": judge_file, "sha256": judge_hash}
    matching_judge_entries = [
        entry for entry in evidence_entries
        if isinstance(entry, dict) and entry.get("path") == judge_file
    ]
    if matching_judge_entries:
        if len(matching_judge_entries) != 1 or matching_judge_entries[0].get("sha256") != judge_hash:
            raise ManifestError("selected_evidence_manifest has a stale selected Judge binding")
    else:
        evidence_entries.append(selected_judge_entry)
    manifest["selected_evidence_manifest"] = _validate_manifest_entries(
        root, manifest.get("selected_evidence_manifest"), "selected_evidence_manifest"
    )
    _merge_authoritative_binding(
        manifest,
        selected_judge={"path": judge_file, "sha256": judge_hash},
        judge_summary=_authoritative_summary(judge),
    )
    history_errors: list[str] = []
    historical_evidence = WEB_HISTORY.collect_history_evidence(
        root,
        workflow_state,
        errors=history_errors,
    )
    if history_errors:
        raise ManifestError("historical evidence chain is invalid: " + "; ".join(history_errors))
    if historical_evidence:
        manifest["historical_evidence"] = historical_evidence
    elif "historical_evidence" in manifest:
        raise ManifestError("historical_evidence is present but no registered history Fetch supports it")
    expected_gate = SUGGESTIONS.derive_follow_up_search_gate(
        judge,
        [compare for compare, _path, _hash in compare_records],
        workflow_state,
        feature_records=feature_records,
    )
    expected_targets = SUGGESTIONS.derive_follow_up_target_features(
        judge,
        feature_ids,
        workflow_state,
        [compare for compare, _path, _hash in compare_records],
        feature_records=feature_records,
    )
    supplied_follow_up = manifest.get("follow_up_search")
    if supplied_follow_up is None:
        if expected_gate.get("required") is True:
            raise ManifestError(
                "report follow_up_search is required when the recomputed gate requires suggestions"
            )
        supplied_follow_up = {
            "required": False,
            "reason": expected_gate["reason"],
            "suggestions": [],
        }
    if allow_pending_follow_up and expected_gate.get("required") is True and supplied_follow_up == {
        "required": True, "reason": expected_gate["reason"], "suggestions": [],
    }:
        manifest["follow_up_search"] = supplied_follow_up
        manifest["follow_up_target_features"] = expected_targets
        manifest["preparation_status"] = "follow_up_required"
        return manifest
    try:
        manifest["follow_up_search"] = SUGGESTIONS.normalize_and_validate_follow_up_search(
            supplied_follow_up,
            expected_gate=expected_gate,
            expected_targets=expected_targets,
            selected_feature_ids=feature_ids,
            label="report follow_up_search",
        )
    except SUGGESTIONS.SearchExpressionError as exc:
        raise ManifestError(str(exc)) from exc
    manifest.pop("preparation_status", None)
    manifest.pop("follow_up_target_features", None)
    return manifest


def discover_follow_up_context(
    workspace_root: Path,
    attempt_id: str,
    *,
    attempt_dir: str | None = None,
) -> dict[str, Any]:
    """Read the selected evidence and return the coordinator's gate context.

    This is a read-only discovery step.  It validates the same selected Judge,
    Feature, and Compare provenance as manifest preparation, but it does not
    require coordinator-authored query expressions and never writes
    ``report.json``.  A required gate intentionally returns an empty
    ``suggestions`` array here; that shape is discovery output, not a publishable
    report payload.
    """

    root = _validate_workspace_root(workspace_root)
    expected_dir = f"attempts/report/{attempt_id}"
    attempt_dir_value = attempt_dir or expected_dir
    state = _load_state(root)
    _validate_report_attempt(state, attempt_id, attempt_dir_value, require_running=True)
    judge, _path, judge_file, judge_hash, _task = _selected_judge(root, state)
    task_info, compare_records = _validate_selected_judge_provenance(root, state, judge)

    tasks = state.get("tasks")
    feature_task = tasks.get("feature") if isinstance(tasks, dict) else None
    feature_ids: list[str] = []
    feature_records: list[dict[str, Any]] = []
    if isinstance(feature_task, dict):
        feature, _feature_path, _feature_file, _feature_hash = _validate_attempt_output(
            root, "feature", feature_task, expected_agent="feature"
        )
        feature_items = feature.get("atomic_features")
        if isinstance(feature_items, list):
            feature_records = [item for item in feature_items if isinstance(item, dict)]
            feature_ids = [
                item["id"]
                for item in feature_items
                if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
            ]

    compare_results = [compare for compare, _path, _hash in compare_records]
    gate = SUGGESTIONS.derive_follow_up_search_gate(
        judge,
        compare_results,
        state,
        feature_records=feature_records,
    )
    targets = SUGGESTIONS.derive_follow_up_target_features(
        judge,
        feature_ids,
        state,
        compare_results,
        feature_records=feature_records,
    )
    return {
        "status": "ready",
        "attempt_id": attempt_id,
        "output_file": f"{attempt_dir_value}/report.json",
        "selected_judge": {"path": judge_file, "sha256": judge_hash},
        "judge_summary": _authoritative_summary(judge),
        "follow_up_search": {
            "required": gate["required"],
            "reason": gate["reason"],
            "suggestions": [],
        },
        "target_features": targets,
        "task_id": task_info.get("task_id", state.get("task_id")),
        "publication_number": task_info.get("publication_number"),
    }


def _collision(path: Path) -> ManifestError:
    return ManifestError(f"report manifest output collision: {path}")


def _install_immutable(path: Path, payload: bytes, *, replace_existing: bool = False) -> bool:
    """Install bytes without clobbering a new retry destination."""
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_file():
            raise ManifestError(f"report manifest destination is not a regular file: {path}")
        if path.read_bytes() == payload:
            return False
        if not replace_existing:
            raise _collision(path)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=path.parent, prefix=".report-manifest-", delete=False) as handle:
            temp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            if replace_existing:
                os.replace(temp_path, path)
                temp_path = None
            else:
                os.link(temp_path, path)
        except FileExistsError:
            if not replace_existing and path.is_file() and not path.is_symlink() and path.read_bytes() == payload:
                return False
            raise _collision(path)
        return True
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass


def prepare_report_manifest(
    workspace_root: Path,
    attempt_id: str,
    *,
    attempt_dir: str | None = None,
    manifest_file: str | None = None,
    base_manifest: Mapping[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    root = _validate_workspace_root(workspace_root)
    expected_dir = f"attempts/report/{attempt_id}"
    attempt_dir_value = attempt_dir or expected_dir
    state = _load_state(root)
    _validate_report_attempt(state, attempt_id, attempt_dir_value, require_running=not dry_run)
    default_manifest_file = f"{attempt_dir_value}/report.json"
    destination_file = manifest_file or default_manifest_file
    if destination_file not in {
        default_manifest_file,
        f"{attempt_dir_value}/report.preflight.json",
    }:
        raise ManifestError("report manifest output must be the registered attempt report.json or report.preflight.json")
    destination = _safe_path(root, destination_file, "report manifest output")
    destination_exists = destination.exists() or destination.is_symlink()
    auto_base = base_manifest is None
    if not auto_base and destination_exists:
        raise ManifestError("explicit base manifest requires an empty report attempt destination")
    if auto_base:
        if not destination_exists:
            raise ManifestError("base report manifest is required when destination report.json is absent")
        destination = _safe_path(root, destination_file, "base report manifest", require_file=True)
        base_manifest = _read_json(destination, "base report manifest")
    manifest = build_manifest(
        root,
        attempt_id,
        attempt_dir=attempt_dir_value,
        base_manifest=base_manifest,
        state=state,
    )
    payload = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    installed = False if dry_run else _install_immutable(
        destination,
        payload,
        replace_existing=auto_base and destination_exists,
    )
    target_features: list[str] = []
    for suggestion in manifest.get("follow_up_search", {}).get("suggestions", []):
        if not isinstance(suggestion, Mapping):
            continue
        for feature_id in suggestion.get("target_features", []):
            if isinstance(feature_id, str) and feature_id not in target_features:
                target_features.append(feature_id)
    return {
        "status": "ready" if dry_run else ("prepared" if installed else "reused"),
        "attempt_id": attempt_id,
        "output_file": _relative(root, destination, "report manifest output"),
        "selected_judge": manifest["selected_judge"],
        "judge_summary": manifest["judge_summary"],
        "follow_up_search": manifest["follow_up_search"],
        "target_features": target_features,
        "manifest": manifest if dry_run else None,
    }


def _registered_terminal_result(root: Path, state: Mapping[str, Any], relative: str) -> dict[str, Any]:
    """Read an exact registered terminal result with its immutable byte hash."""
    matches = [attempt for task in state.get("tasks", {}).values() if isinstance(task, Mapping)
               for attempt in task.get("attempts", []) if isinstance(attempt, Mapping) and attempt.get("output_file") == relative]
    if len(matches) != 1 or matches[0].get("status") not in {"completed", "late_completed", "failed", "interrupted"}:
        raise ManifestError("paper disclosure result must be one exact registered terminal output")
    path = _safe_path(root, relative, "paper disclosure result", require_file=True)
    if matches[0].get("result_sha256") != sha256_file(path):
        raise ManifestError("paper disclosure result SHA-256 does not match registered bytes")
    return _read_json(path, "paper disclosure result")


def _failed_paper_disclosure(root: Path, state: Mapping[str, Any], judge: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Account for current failed papers using registered pointers only."""
    disclosed: list[dict[str, Any]] = []
    missing = set(SUGGESTIONS.ordinary_missing_feature_ids(judge)) | SUGGESTIONS.common_knowledge_feature_ids(judge)
    documents = state.get("documents", {})
    tasks = state.get("tasks", {})
    for document_id, document in documents.items() if isinstance(documents, Mapping) else []:
        if not isinstance(document, Mapping) or document.get("doc_type") != "paper":
            continue
        task = tasks.get(document.get("task_key")) if isinstance(tasks, Mapping) else None
        attempts = task.get("attempts", []) if isinstance(task, Mapping) else []
        pointer = document.get("selected_result_file")
        if pointer is None and document.get("selected_f_attempt") is not None:
            selected = [item for item in attempts if isinstance(item, Mapping) and item.get("attempt_id") == document["selected_f_attempt"]]
            if len(selected) != 1:
                raise ManifestError("paper disclosure selected Fetch pointer is not registered")
            pointer = selected[0].get("output_file")
        if pointer is None:
            terminal = [item for item in attempts if isinstance(item, Mapping) and item.get("status") in {"completed", "late_completed", "failed", "interrupted"}]
            if terminal:
                pointer = terminal[-1].get("output_file")
        declared_pointer = pointer
        fetched = None
        if isinstance(pointer, str):
            declared = [item for item in attempts if isinstance(item, Mapping) and item.get("output_file") == pointer]
            if not declared:
                # A legacy document may omit task_key; verify its explicit
                # result pointer against the full registered task ledger.
                declared = [item for entry in tasks.values() if isinstance(entry, Mapping) for item in entry.get("attempts", []) if isinstance(item, Mapping) and item.get("output_file") == pointer]
            if len(declared) != 1 or declared[0].get("status") not in {"completed", "late_completed", "failed", "interrupted"}:
                raise ManifestError("paper disclosure output is not one registered terminal result")
            output_path = _safe_path(root, pointer, "paper disclosure output")
            if output_path.exists():
                fetched = _registered_terminal_result(root, state, pointer)
            else:
                pointer = None
        status = "abandoned" if document.get("f_status") == "abandoned" else fetched.get("status") if isinstance(fetched, Mapping) else document.get("f_status", document.get("status"))
        if status not in {"failed", "partial", "abandoned"}:
            continue
        if fetched is not None and not (
            fetched.get("mode") == "paper_doi"
            or (fetched.get("mode") == "candidate_document" and fetched.get("doc_type") == "paper")
        ):
            continue
        fetched = fetched or {}
        external_id = fetched.get("external_doc_id", document.get("external_doc_id", document_id))
        h_pointer = fetched.get("h_result_file", document.get("h_result_file"))
        screen = _registered_terminal_result(root, state, h_pointer) if isinstance(h_pointer, str) else {}
        matched: list[str] = []
        for field in ("need_fulltext", "ranked_candidates", "candidates", "relevant_documents"):
            for item in screen.get(field, []) if isinstance(screen.get(field), list) else []:
                if isinstance(item, Mapping) and item.get("external_doc_id") == external_id:
                    matched = [value for value in item.get("matched_features", []) if isinstance(value, str) and value in missing]
        reason = document.get("reason", document.get("abandonment_reason"))
        manual = document.get("manual_fulltext_status")
        if manual not in {"not_required", "requested", "user_declined", "manual_failed"}:
            manual = "user_declined" if reason == "user_declined_manual_fulltext" else "manual_failed" if fetched.get("method") == "manual_fulltext_ocr" else "requested" if document.get("f_status") == "awaiting_manual" or document.get("manual_fulltext_path") else "not_required"
        disclosed.append({
            "external_doc_id": external_id, "doc_id": fetched.get("doc_id", document.get("doc_id", document_id)),
            "title": fetched.get("title", document.get("title")),
            "doi": fetched.get("doi") or document.get("doi") or (
                fetched.get("doc_id") if fetched.get("mode") == "candidate_document" and fetched.get("identity_kind") == "doi" else None
            ),
            "source_round_id": fetched.get("source_round_id", document.get("source_round_id")), "status": status,
            "error_code": fetched.get("error_code"), "failure_reason": fetched.get("error") or reason,
            "identity_check_status": fetched.get("identity_check", {}).get("status") if isinstance(fetched.get("identity_check"), Mapping) else None,
            "affected_feature_ids": matched, "manual_fulltext_status": manual,
            "h_result_file": h_pointer, "f_result_file": pointer,
            "registered_f_output_file": declared_pointer,
            "result_availability": "verified" if pointer else "missing" if declared_pointer else "not_produced",
        })
    return disclosed


def _current_manifest_base(root: Path, state: Mapping[str, Any], attempt: Mapping[str, Any]) -> dict[str, Any]:
    """Copy authoritative bindings and disclosure facts, never prior Report analysis."""
    judge, _path, judge_file, judge_hash, _task = _selected_judge(root, state)
    _validate_selected_judge_provenance(root, state, judge)
    base: dict[str, Any] = {"contract_version": 7, "failed_paper_fulltexts": _failed_paper_disclosure(root, state, judge)}
    io = attempt.get("role_io")
    if isinstance(io, Mapping):
        expected_context = V7.report_context(state)
        if io.get("report_context") != expected_context:
            raise ManifestError("Report material, obligation, intent, or evidence context changed after dispatch")
        current_io = V7.derive_role_io(root, state, "report", {})
        if io.get("selected_inputs") != current_io.get("selected_inputs"):
            raise ManifestError("Report selected inputs changed after dispatch")
        base["report_context"] = copy.deepcopy(expected_context)
        entries = [{"path": item["path"], "sha256": item["sha256"]} for item in io["selected_inputs"]]
        # Multiple typed bindings may name one file. Retain all typed bindings
        # separately while the byte manifest contains each path exactly once.
        base["selected_input_bindings"] = copy.deepcopy(io["selected_inputs"])
        unique: dict[str, dict[str, str]] = {}
        for entry in entries:
            if entry["path"] in unique and unique[entry["path"]] != entry:
                raise ManifestError("Report selected inputs contain conflicting hashes")
            unique[entry["path"]] = entry
        base["selected_evidence_manifest"] = list(unique.values())
    else:
        raise ManifestError("v7 Report requires authoritative role_io with frozen selected inputs and report context")
    for field in ("legal_conclusion_ready", "conclusion_status", "coverage_limitations", "compare_document_groups", "compare_identity_resolutions"):
        if field in judge:
            base[field] = copy.deepcopy(judge[field])
    # Review support stays outside the analytical evidence manifest.
    support = state.get("review_support_documents", {})
    if isinstance(support, Mapping) and support:
        spec = importlib.util.spec_from_file_location("report_manifest_support_validator", ROOT / "scripts" / "validate_workflow_contract.py")
        assert spec and spec.loader
        validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validator)
        errors: list[str] = []
        base["review_support_manifest"] = validator.validate_review_support_documents(root, dict(state), errors)
        if errors:
            raise ManifestError("selected review support is invalid: " + "; ".join(errors))
        support_paths = {entry["path"] for entry in base["review_support_manifest"]}
        base["selected_evidence_manifest"] = [entry for entry in base["selected_evidence_manifest"] if entry["path"] not in support_paths]
    return base


def prepare_current_report_manifest(
    workspace_root: Path,
    attempt_id: str,
    *,
    manifest_file: str | None = None,
    follow_up_search: Mapping[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Initialize or complete a v7 staging manifest using current evidence only.

    Required query expressions are coordinator-authored. An initial pending
    scaffold is reviewable but cannot pass the strict publication gate.
    Existing staging bindings are checked before any permitted completion.
    """
    root = _validate_workspace_root(workspace_root)
    state = _load_state(root)
    attempt_dir = f"attempts/report/{attempt_id}"
    attempt = _validate_report_attempt(state, attempt_id, attempt_dir, require_running=not dry_run)
    if state.get("contract_version") != 7 or attempt.get("contract_version") != 7:
        raise ManifestError("current-evidence Report preparation requires a registered v7 attempt")
    destination_file = manifest_file or f"{attempt_dir}/report.preflight.json"
    if destination_file != f"{attempt_dir}/report.preflight.json":
        raise ManifestError("current-evidence Report preparation writes only report.preflight.json")
    destination = _safe_path(root, destination_file, "report manifest output")
    base = _current_manifest_base(root, state, attempt)
    context = discover_follow_up_context(root, attempt_id)
    base["follow_up_search"] = dict(follow_up_search) if follow_up_search is not None else context["follow_up_search"]
    manifest = build_manifest(root, attempt_id, base_manifest=base, state=state, allow_pending_follow_up=True)
    exists = destination.exists() or destination.is_symlink()
    if exists:
        existing = _read_json(_safe_path(root, destination_file, "report staging manifest", require_file=True), "report staging manifest")
        # Complete only query expressions; no silent rebinding of an existing
        # draft to a newer Judge/material/obligation context is permitted.
        for key, value in manifest.items():
            if key not in {"follow_up_search", "preparation_status", "follow_up_target_features"} and existing.get(key) != value:
                raise ManifestError(f"report staging manifest {key} is stale")
        if follow_up_search is None:
            manifest = build_manifest(root, attempt_id, base_manifest=existing, state=state, allow_pending_follow_up=True)
    payload = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    installed = False if dry_run else _install_immutable(destination, payload, replace_existing=exists)
    pending = manifest.get("preparation_status") == "follow_up_required"
    return {
        "status": "ready" if dry_run else ("prepared" if installed else "reused"),
        "attempt_id": attempt_id, "output_file": destination_file,
        "selected_judge": manifest["selected_judge"], "judge_summary": manifest["judge_summary"],
        "follow_up_search": manifest["follow_up_search"],
        "target_features": context["target_features"],
        "manifest_ready": not pending,
        "pending_requirements": ["coordinator_follow_up_search_expressions"] if pending else [],
        "manifest": manifest if dry_run else None,
    }


def _load_base_manifest(root: Path, value: str | None) -> dict[str, Any] | None:
    if value is None:
        return None
    path = _safe_path(root, value, "base report manifest", require_file=True)
    relative = _relative(root, path, "base report manifest")
    match = re.fullmatch(r"attempts/report/(attempt_\d{3})/report\.json", relative)
    if match is None:
        raise ManifestError("base report manifest must be a previous report attempt artifact")
    state = _load_state(root)
    tasks = state.get("tasks")
    report_task = tasks.get("report") if isinstance(tasks, dict) else None
    if not isinstance(report_task, dict):
        raise ManifestError("workflow_state.tasks.report is required for base report manifest")
    previous = _attempt_by_id(report_task, match.group(1), "base report task")
    if previous.get("status") not in {"failed", "interrupted"}:
        raise ManifestError("base report manifest must belong to a previous failed attempt")
    if previous.get("attempt_dir") != f"attempts/report/{match.group(1)}":
        raise ManifestError("base report manifest is outside its registered attempt")
    return _read_json(path, "base report manifest")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument(
        "--attempt-id",
        help="registered report attempt; omit only with --print-history-disclosure",
    )
    parser.add_argument("--attempt-dir")
    parser.add_argument(
        "--manifest-file",
        help="optional registered attempt-local report.preflight.json destination for v7 draft publication",
    )
    parser.add_argument(
        "--base-manifest",
        help="previous failed report.json for retry/recovery; omit for an existing live attempt-local report.json",
    )
    parser.add_argument("--current-evidence", action="store_true", help="initialize/complete the current v7 staging manifest without a historical base")
    parser.add_argument("--follow-up-file", help="exact case-relative JSON payload containing coordinator-authored follow_up_search")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--follow-up-context",
        action="store_true",
        help="read-only gate/target discovery; does not require or write report.json",
    )
    parser.add_argument(
        "--print-history-disclosure",
        action="store_true",
        help="read-only rendering of machine-derived Web history evidence for Report prose",
    )
    args = parser.parse_args(argv)
    try:
        root = _validate_workspace_root(args.workspace_root)
        if args.print_history_disclosure:
            if any(
                (
                    args.attempt_id is not None,
                    args.attempt_dir is not None,
                    args.base_manifest is not None,
                    args.dry_run,
                    args.follow_up_context,
                )
            ):
                raise ManifestError(
                    "--print-history-disclosure cannot be combined with report attempt or preparation options"
                )
            history_errors: list[str] = []
            entries = WEB_HISTORY.collect_history_evidence(
                root,
                _load_state(root),
                errors=history_errors,
            )
            if history_errors:
                raise ManifestError("historical evidence chain is invalid: " + "; ".join(history_errors))
            print(WEB_HISTORY.history_markdown_disclosure(entries))
            return 0
        if args.attempt_id is None:
            raise ManifestError("--attempt-id is required unless --print-history-disclosure is used")
        if args.current_evidence:
            if args.base_manifest is not None or args.follow_up_context or args.print_history_disclosure:
                raise ManifestError("--current-evidence cannot be combined with historical base or discovery modes")
            if args.attempt_dir is not None and args.attempt_dir != f"attempts/report/{args.attempt_id}":
                raise ManifestError("report attempt_dir must match its registered namespace")
            follow_up = _read_json(_safe_path(root, args.follow_up_file, "follow-up payload", require_file=True), "follow-up payload") if args.follow_up_file else None
            result = prepare_current_report_manifest(root, args.attempt_id, manifest_file=args.manifest_file, follow_up_search=follow_up, dry_run=args.dry_run)
        elif args.follow_up_file is not None:
            raise ManifestError("--follow-up-file requires --current-evidence")
        elif args.follow_up_context:
            if args.base_manifest is not None or args.dry_run:
                raise ManifestError("--follow-up-context cannot be combined with --base-manifest or --dry-run")
            result = discover_follow_up_context(
                root,
                args.attempt_id,
                attempt_dir=args.attempt_dir,
            )
        else:
            base = _load_base_manifest(root, args.base_manifest)
            result = prepare_report_manifest(
                root,
                args.attempt_id,
                attempt_dir=args.attempt_dir,
                manifest_file=args.manifest_file,
                base_manifest=base,
                dry_run=args.dry_run,
            )
    except (ManifestError, OSError) as exc:
        print(f"report manifest gate blocked: {exc}", file=sys.stderr)
        return 2
    result.pop("manifest", None)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
