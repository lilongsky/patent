#!/usr/bin/env python3
"""Prepare, check, and freeze one v7 Report attempt's local artifacts.

The helper never writes root-level delivery files.  The coordinator may publish
those only after its state transaction selects this attempt.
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
ATTEMPT_RE = re.compile(r"^attempt_\d{3}$")


def _load(name: str, leaf: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / leaf)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SECURITY = _load("prepare_report_result_security", "reply_security.py")
DRAFT_CHECK = _load("prepare_report_result_draft_check", "check_report_draft.py")
MANIFEST = _load("prepare_report_result_manifest", "prepare_report_manifest.py")


class ReportResultError(ValueError):
    """A v7 Report attempt is unregistered, invalid, or cannot be frozen."""


def _case_root(task_dir: Path) -> Path:
    task_dir = Path(task_dir)
    if not task_dir.is_absolute() or task_dir.is_symlink():
        raise ReportResultError("task directory must be an absolute non-symlink case directory")
    try:
        root = task_dir.resolve(strict=True)
    except OSError as exc:
        raise ReportResultError(f"task directory is unreadable: {exc}") from exc
    if not root.is_dir():
        raise ReportResultError("task directory must be a directory")
    return root


def _attempt(root: Path, task_key: str, attempt_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    if task_key != "report":
        raise ReportResultError("Report result helper requires task_key='report'")
    if not isinstance(attempt_id, str) or not ATTEMPT_RE.fullmatch(attempt_id):
        raise ReportResultError("report attempt_id must match attempt_NNN")
    state_snapshot = SECURITY.read_relative(root, "workflow_state.json", "workflow state")
    state = SECURITY.parse_json(state_snapshot, "workflow state")
    SECURITY.verify(state_snapshot, "workflow state")
    if state.get("schema_version") != 3 or state.get("contract_version") != 7:
        raise ReportResultError("Report result helper requires a schema-3 contract-7 state")
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    if not isinstance(task, dict) or task.get("agent") != "report":
        raise ReportResultError("workflow_state.tasks.report is required")
    attempts = task.get("attempts")
    matching = [entry for entry in attempts if isinstance(entry, dict) and entry.get("attempt_id") == attempt_id] if isinstance(attempts, list) else []
    if len(matching) != 1:
        raise ReportResultError(f"Report task must contain exactly one {attempt_id}")
    attempt = matching[0]
    expected_dir = f"attempts/report/{attempt_id}"
    expected_output = f"{expected_dir}/report.md"
    if (
        task.get("status") != "running"
        or task.get("selected_attempt") is not None
        or attempt.get("status") != "running"
        or attempt.get("contract_version") != 7
        or attempt.get("attempt_dir") != expected_dir
        or attempt.get("output_file") != expected_output
    ):
        raise ReportResultError("Report attempt must be the registered, unselected running v7 attempt")
    executor = attempt.get("executor")
    if not isinstance(executor, dict) or executor.get("mode") not in {"specialist", "coordinator"}:
        raise ReportResultError("Report attempt executor mode is invalid")
    if not isinstance(executor.get("execution_id"), str) or not executor["execution_id"].strip():
        raise ReportResultError("Report attempt execution_id is invalid")
    markers = state.get("running_tasks")
    matches = [
        marker for marker in markers
        if isinstance(marker, dict)
        and marker.get("task_key") == task_key
        and marker.get("attempt_id") == attempt_id
    ] if isinstance(markers, list) else []
    if len(matches) != 1:
        raise ReportResultError("Report attempt requires exactly one matching running_tasks marker")
    marker = matches[0]
    if (
        marker.get("status") != "running"
        or marker.get("contract_version") != 7
        or marker.get("agent") != "report"
        or marker.get("attempt_dir") != expected_dir
        or marker.get("output_file") != expected_output
        or marker.get("input_files") != attempt.get("input_files")
        or marker.get("executor") != executor
    ):
        raise ReportResultError("Report running marker does not match the registered attempt")
    relative_parts = SECURITY.relative_parts(expected_dir)
    current = root
    for component in relative_parts:
        current = current / component
        if current.is_symlink():
            raise ReportResultError("Report attempt directory contains an untrusted symlink")
    if not current.is_dir():
        raise ReportResultError("Report attempt directory must already exist")
    return state, attempt


def _paths(task_dir: Path, task_key: str, attempt_id: str, *, initialize: bool = False) -> dict[str, Any]:
    """Validate current staging bindings; create them only for explicit init."""
    root = _case_root(task_dir)
    _state, attempt = _attempt(root, task_key, attempt_id)
    attempt_dir = attempt["attempt_dir"]
    prepared = MANIFEST.prepare_current_report_manifest(root, attempt_id, dry_run=not initialize)
    return {
        "status": "ready",
        "task_key": task_key,
        "attempt_id": attempt_id,
        "draft_file": f"{attempt_dir}/report.preflight.md",
        "manifest_file": f"{attempt_dir}/report.preflight.json",
        "output_file": attempt["output_file"],
        "failure_disclosure": attempt["role_io"]["failure_disclosure"],
        **{key: prepared[key] for key in ("manifest_ready", "pending_requirements", "follow_up_search", "target_features")},
    }


def init(task_dir: Path, task_key: str, attempt_id: str) -> dict[str, Any]:
    """Create the current-evidence staging manifest and return attempt paths."""
    return _paths(task_dir, task_key, attempt_id, initialize=True)


def check(task_dir: Path, task_key: str, attempt_id: str) -> dict[str, Any]:
    """Strictly validate the mutable draft and its staged manifest.

    Invalid content is returned as ``status='invalid'`` with diagnostics so a
    coordinator can correct the draft in the same running attempt.
    """
    root = _case_root(task_dir)
    paths = _paths(root, task_key, attempt_id)
    result = DRAFT_CHECK.check_report_draft(root, paths["draft_file"], with_state=True)
    result.update({
        "task_key": task_key,
        "attempt_id": attempt_id,
        "draft_file": paths["draft_file"],
        "manifest_file": paths["manifest_file"],
        "output_file": paths["output_file"],
    })
    return result


def _final_manifest_bytes(draft: bytes, manifest: bytes) -> bytes:
    """Bind any already-declared Markdown hash fields at freeze time."""
    try:
        value = json.loads(manifest.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ReportResultError(f"report preflight manifest is unreadable: {exc}") from exc
    if not isinstance(value, dict):
        raise ReportResultError("report preflight manifest root must be an object")
    digest = hashlib.sha256(draft).hexdigest()
    for field in ("report_sha256", "report_markdown_sha256", "markdown_sha256"):
        if field in value:
            value[field] = digest
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def publish(task_dir: Path, task_key: str, attempt_id: str) -> dict[str, Any]:
    """Freeze validated report bytes into this attempt only, without replacing.

    Raises ``ReportResultError`` on an invalid draft, stale state, or a
    conflicting immutable destination. This function never writes root files
    and never selects or mutates workflow state.
    """
    root = _case_root(task_dir)
    receipt = check(root, task_key, attempt_id)
    if not receipt.get("valid"):
        issues = receipt.get("errors", [])
        raise ReportResultError("report draft rejected: " + "; ".join(str(item) for item in issues[:8]))

    paths = _paths(root, task_key, attempt_id)
    draft = SECURITY.read_relative(root, paths["draft_file"], "report preflight draft")
    manifest = SECURITY.read_relative(root, paths["manifest_file"], "report preflight manifest")
    if draft.digest != receipt.get("report_sha256") or manifest.digest != receipt.get("manifest_sha256"):
        raise ReportResultError("report draft or manifest changed after strict validation")
    final_manifest = _final_manifest_bytes(draft.data, manifest.data)
    SECURITY.verify(draft, "report preflight draft")
    SECURITY.verify(manifest, "report preflight manifest")

    output_file = paths["output_file"]
    manifest_file = str(Path(output_file).with_name("report.json"))
    try:
        SECURITY.install_bytes(root / output_file, draft.data, allow_existing_same=True, label="attempt report")
        SECURITY.install_bytes(root / manifest_file, final_manifest, allow_existing_same=True, label="attempt report manifest")
    except (OSError, SECURITY.SecurityError) as exc:
        raise ReportResultError(f"cannot install immutable attempt Report artifacts: {exc}") from exc
    return {
        "status": "published",
        "task_key": task_key,
        "attempt_id": attempt_id,
        "output_file": output_file,
        "manifest_file": manifest_file,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True, type=Path, help="absolute case directory")
    parser.add_argument("--task-key", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("action", choices=("init", "check", "publish"))
    args = parser.parse_args(argv)
    try:
        result = globals()[args.action](args.task, args.task_key, args.attempt_id)
    except (ReportResultError, ValueError, OSError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, separators=(",", ":")))
        return 1
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 1 if args.action == "check" and not result.get("valid") else 0


if __name__ == "__main__":
    raise SystemExit(main())
