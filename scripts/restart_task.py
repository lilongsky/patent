#!/usr/bin/env python3
"""Archive one patent run and recreate its workspace for an explicit restart."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import stat
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = (ROOT / "workspace").resolve()
PUBLICATION_RE = re.compile(r"CN\d+A")
_UPDATER_SPEC = importlib.util.spec_from_file_location(
    "restart_task_workflow_state", ROOT / "scripts" / "update_workflow_state.py"
)
assert _UPDATER_SPEC and _UPDATER_SPEC.loader
UPDATER = importlib.util.module_from_spec(_UPDATER_SPEC)
_UPDATER_SPEC.loader.exec_module(UPDATER)


class ManualRecoveryRequired(ValueError):
    """The current case root cannot be interpreted as a fresh run."""


def _load_object(path: Path, label: str) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must be a regular file")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} is unreadable: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def _validate_workspace(root: Path, workspace: Path) -> Path:
    root = Path(os.path.abspath(root))
    if root.is_symlink():
        raise ValueError("workspace_root must not be a symlink")
    root = root.resolve()
    workspace = workspace.resolve()
    if root.parent != workspace or PUBLICATION_RE.fullmatch(root.name) is None:
        raise ValueError("workspace_root must be workspace/CN...A")
    try:
        info = root.stat()
    except FileNotFoundError as exc:
        raise ValueError("workspace_root does not exist") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("workspace_root must be a directory")
    if next(root.iterdir(), None) is None:
        history = workspace / ".history" / root.name
        if history.is_symlink():
            raise ValueError("workspace history must not be a symlink")
        has_archive = history.is_dir() and any(
            item.name.startswith("run_") and item.is_dir() and not item.is_symlink()
            for item in history.iterdir()
        )
        if has_archive:
            raise ManualRecoveryRequired(
                "workspace_root is empty while archived runs exist; manual recovery is required"
            )
        raise ValueError("workspace_root is already empty")

    state_path = root / "workflow_state.json"
    task_info_path = root / "task_info.json"
    if state_path.exists() or state_path.is_symlink():
        state = _load_object(state_path, "workflow_state.json")
        running = state.get("running_tasks", [])
        if not isinstance(running, list):
            raise ValueError("workflow_state.running_tasks must be an array")
        if running:
            raise ValueError("cannot restart while workflow_state.running_tasks is non-empty")
        if state.get("task_id") not in {None, root.name}:
            raise ValueError("workflow_state.task_id does not match workspace_root")
    elif task_info_path.exists() or task_info_path.is_symlink():
        task_info = _load_object(task_info_path, "task_info.json")
        if task_info.get("task_id") not in {None, root.name}:
            raise ValueError("task_info.task_id does not match workspace_root")
    else:
        raise ValueError("workspace_root has neither workflow_state.json nor task_info.json")
    return root


def restart_task(root: Path, *, workspace: Path = WORKSPACE) -> Path:
    workspace = workspace.resolve()
    requested_root = Path(os.path.abspath(str(root)))

    def archive_locked(_root_fd: int) -> Path:
        # ``update_workflow_state.py`` locks the case-root directory itself.
        # Reuse that lock for the check and rename so no state update can add a
        # running task after this check but before the old run is archived.
        root = _validate_workspace(requested_root, workspace)
        history_root = workspace / ".history"
        if history_root.is_symlink():
            raise ValueError("workspace history must not be a symlink")
        history_root.mkdir(mode=0o700, exist_ok=True)
        history = history_root / root.name
        history.mkdir(mode=0o700, exist_ok=True)
        if history.is_symlink():
            raise ValueError("workspace history must not be a symlink")
        sequence = 1
        archived = history / f"run_{sequence:03d}"
        while archived.exists() or archived.is_symlink():
            sequence += 1
            archived = history / f"run_{sequence:03d}"
        os.rename(root, archived)
        try:
            root.mkdir(mode=0o700)
        except Exception:
            os.rename(archived, root)
            raise
        return archived

    return UPDATER.with_workflow_root_lock(requested_root, archive_locked)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--confirm-publication-number", required=True)
    args = parser.parse_args()
    if args.confirm_publication_number != args.workspace_root.name:
        print("TASK_RESTART_FAILED: confirmation does not match workspace_root")
        return 1
    try:
        archived = restart_task(args.workspace_root)
    except ManualRecoveryRequired as exc:
        print(f"TASK_RESTART_MANUAL_RECOVERY_REQUIRED: {exc}")
        return 2
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"TASK_RESTART_FAILED: {exc}")
        return 1
    print(f"task_restart: OK archived={archived} workspace={args.workspace_root.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
