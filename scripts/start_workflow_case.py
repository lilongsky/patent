#!/usr/bin/env python3
"""Create the immutable initial state for one ordinary CN A case.

This helper owns contract-7 case initialization only.  It does not register an
agent attempt, dispatch a runtime, call a provider, or restart an existing
case.  Once a state file exists, recovery/continuation helpers own all later
writes.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any


PUBLICATION_RE = re.compile(r"^CN[0-9]{1,15}A$")
STATE_NAME = "workflow_state.json"
WORKSPACE_NAME = "workspace"
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
RECOVERY_EXIT = 2
VALIDATOR_PATH = Path(__file__).resolve().with_name("validate_workflow_contract.py")
_V7_SPEC = importlib.util.spec_from_file_location(
    "start_workflow_case_v7", Path(__file__).resolve().with_name("workflow_v7.py")
)
assert _V7_SPEC and _V7_SPEC.loader
WORKFLOW_V7 = importlib.util.module_from_spec(_V7_SPEC)
_V7_SPEC.loader.exec_module(WORKFLOW_V7)
# The repository currently defines a revision for validation receipts, but no
# separate workflow-state schema revision.  Keep that provenance explicit
# until the state contract publishes its own revision constant.
VALIDATION_RECEIPT_SCHEMA_REVISION = "1"


class CaseInitError(ValueError):
    """The requested path is not a safe fresh case root."""


class CaseRecoveryRequired(CaseInitError):
    """An existing state or archived run requires the recovery workflow."""


def _publication_number(value: object) -> str:
    if not isinstance(value, str) or PUBLICATION_RE.fullmatch(value) is None:
        raise CaseInitError("publication_number must be a canonical CN A publication number")
    return value


def _raw_absolute_path(value: object) -> Path:
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    if not isinstance(value, str) or not value:
        raise CaseInitError("workspace_root must be an absolute path")
    raw = Path(value)
    if not raw.is_absolute():
        raise CaseInitError("workspace_root must be an absolute path")
    # Do not silently reinterpret traversal syntax supplied by a caller.  A
    # resolved path can be below the intended workspace while still hiding an
    # accidental or injected directory escape in the invocation.
    if any(part in {".", ".."} for part in raw.parts):
        raise CaseInitError("workspace_root must not contain . or .. path components")
    if "\x00" in value or any(ord(char) < 32 for char in value):
        raise CaseInitError("workspace_root contains a control character")
    return Path(os.path.abspath(value))


def _is_repo_root(path: Path) -> bool:
    """Recognize a checkout root without following a case's content."""
    return (
        (path / ".git").exists()
        or ((path / "scripts").is_dir() and (path / ".codex").is_dir())
    )


def _assert_parent(workspace: Path) -> Path:
    if workspace.is_symlink() or not workspace.is_dir():
        raise CaseInitError("workspace_root parent must be a regular directory")
    if workspace.name != WORKSPACE_NAME:
        raise CaseInitError("workspace_root must be a direct child of a workspace directory")
    if _is_repo_root(workspace):
        raise CaseInitError("workspace_root parent must not be the repository root")
    if workspace.resolve(strict=True) != REPOSITORY_ROOT / WORKSPACE_NAME:
        raise CaseInitError("workspace_root must be below this repository workspace/<case>; external files are import sources, not case roots")
    return workspace.resolve(strict=True)


def _assert_case_location(root: Path, publication: str) -> tuple[Path, Path]:
    """Validate a case directory under this checkout's existing workspace."""
    if _is_repo_root(root):
        raise CaseInitError("workspace_root must be a case directory, not the repository root")
    workspace = _assert_parent(root.parent)
    resolved_root = root.resolve(strict=False)
    if resolved_root.parent != workspace:
        raise CaseInitError("workspace_root resolves outside its workspace directory")
    if root.is_symlink():
        raise CaseInitError("workspace_root must not be a symlink")
    return workspace, resolved_root


def resolve_case_root(publication_number: str, workspace_root: str | os.PathLike[str] | None = None) -> Path:
    """Select the checkout-local default or validate an explicitly supplied case.

    Input document paths and process cwd never participate in this decision.
    This function only resolves the location; existing state/history still goes
    through recovery rather than initialization.
    """
    publication = _publication_number(publication_number)
    requested = _raw_absolute_path(
        workspace_root if workspace_root is not None
        else REPOSITORY_ROOT / WORKSPACE_NAME / publication
    )
    _, root = _assert_case_location(requested, publication)
    return root


def _validation_contract() -> dict[str, str]:
    """Return the required validation profile for a new state."""
    return {
        "schema_revision": VALIDATION_RECEIPT_SCHEMA_REVISION,
        "build": hashlib.sha256(VALIDATOR_PATH.read_bytes()).hexdigest(),
    }


def _archive_exists(workspace: Path, publication: str) -> bool:
    history_root = workspace / ".history"
    if history_root.is_symlink():
        raise CaseRecoveryRequired("workspace history is a symlink; manual recovery is required")
    if not history_root.exists():
        return False
    if not history_root.is_dir():
        raise CaseRecoveryRequired("workspace history is not a directory; manual recovery is required")
    history_case = history_root / publication
    if history_case.is_symlink():
        raise CaseRecoveryRequired("archived case history is a symlink; manual recovery is required")
    if not history_case.exists():
        return False
    if not history_case.is_dir():
        raise CaseRecoveryRequired("archived case history is not a directory; manual recovery is required")
    # An existing case history directory is enough to require recovery.  This
    # also covers an empty archive directory left by an interrupted maintenance
    # operation; never treat it as a new case.
    return True


def _existing_state(root: Path) -> bool:
    state = root / STATE_NAME
    # lstat semantics matter: a symlink named workflow_state.json is still an
    # existing state claim and must never be replaced or followed.
    try:
        state.lstat()
    except FileNotFoundError:
        return False
    return True


def _initial_state(publication: str) -> dict[str, Any]:
    """Return the contract-7 state shape before target Fetch registration."""
    return {
        "schema_version": 3,
        "contract_version": 7,
        "validation_contract": _validation_contract(),
        "revision": 0,
        "task_id": publication,
        "phase": "target_fetch",
        "next_round_seq": 1,
        "next_batch_seq": 1,
        "provider_calls_used": 0,
        "attempts_used": 0,
        "completed_substantive_rounds": 0,
        "external_inputs": {"prior_art_literature": {"status": "absent"}},
        "target_patent": {
            "task_key": "target_patent",
            "publication_number": publication,
            "status": "not_started",
            "selected_f_attempt": None,
            "selected_result_file": None,
            "selected_fulltext_file": None,
        },
        "search_source_priority": {
            "status": "pending",
            "preferred": None,
            "fallback": None,
            "basis": None,
        },
        "gap_source_routes": {},
        "coverage_gap_exists": False,
        "search_work_pending": False,
        "search_gap_source_files": [],
        "search_loops": {
            "novelty_search": {"status": "not_started"},
            "gap_search": {"status": "not_started"},
            "common_knowledge_evidence": {"status": "not_started"},
        },
        "paper_search_loops": {
            "novelty_search": {"status": "not_started"},
            "gap_search": {"status": "not_started"},
        },
        "web_search_loops": {
            "novelty_search": {
                "status": "not_started",
                "round_id": None,
                "provider_status": None,
                "provider_error": None,
                "outcome": None,
                "termination_reason": None,
            }
        },
        "web_search_rounds": {},
        "rounds": {},
        "paper_rounds": {},
        "documents": {},
        "review_support_documents": {},
        "tasks": {},
        "running_tasks": [],
        "barriers": {},
        "coordination": WORKFLOW_V7.initial_coordination(),
    }


def _directory_entries(root: Path) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(root) as entries:
            return list(entries)
    except OSError as exc:
        raise CaseInitError(f"cannot inspect workspace_root: {exc}") from exc


def _lock_root(root: Path) -> int:
    flags = os.O_RDONLY
    flags |= getattr(os, "O_DIRECTORY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(root, flags)
    except OSError as exc:
        raise CaseInitError(f"workspace_root cannot be opened safely: {exc}") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        os.close(fd)
        raise
    return fd


def _write_exclusive_state(root: Path, payload: bytes) -> None:
    state_path = root / STATE_NAME
    temp_fd: int | None = None
    temp_path: Path | None = None
    try:
        temp_fd, temp_name = tempfile.mkstemp(prefix=f".{STATE_NAME}.", dir=root)
        temp_path = Path(temp_name)
        os.fchmod(temp_fd, stat.S_IRUSR | stat.S_IWUSR)
        view = memoryview(payload)
        while view:
            written = os.write(temp_fd, view)
            if written <= 0:
                raise OSError(errno.EIO, "short write while creating workflow state")
            view = view[written:]
        os.fsync(temp_fd)
        os.close(temp_fd)
        temp_fd = None
        try:
            # link(2) is deliberately used instead of replace(2): a second
            # initializer can never overwrite a state created by the first.
            os.link(temp_path, state_path, follow_symlinks=False)
        except FileExistsError as exc:
            raise CaseRecoveryRequired("workflow_state.json already exists; recovery is required") from exc
        os.unlink(temp_path)
        temp_path = None
        dir_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if temp_fd is not None:
            os.close(temp_fd)
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass


def initialize_case(workspace_root: str | os.PathLike[str], publication_number: str, *, dry_run: bool = False) -> str:
    """Initialize one case and return ``created``/``dry_run``/``recovery``.

    ``CaseRecoveryRequired`` is raised for an existing state or archived run;
    callers must route that result to the dedicated recovery flow.  No state
    file is changed by this function when it raises.
    """
    publication = _publication_number(publication_number)
    requested = resolve_case_root(publication, workspace_root)
    workspace, root = _assert_case_location(requested, publication)

    if _archive_exists(workspace, publication):
        raise CaseRecoveryRequired("archived runs exist for this publication; recovery is required")

    if not root.exists():
        if dry_run:
            return "dry_run"
        try:
            root.mkdir(mode=0o700)
        except FileExistsError:
            # Re-read below under the directory lock; another initializer won
            # the race and owns the resulting state.
            pass
        except OSError as exc:
            raise CaseInitError(f"cannot create workspace_root: {exc}") from exc

    if root.is_symlink() or not root.is_dir():
        raise CaseInitError("workspace_root must be a regular directory")

    lock_fd = _lock_root(root)
    try:
        if _existing_state(root):
            raise CaseRecoveryRequired("workflow_state.json already exists; recovery is required")
        entries = _directory_entries(root)
        if entries:
            raise CaseInitError("workspace_root must be empty before initialization")
        if _archive_exists(workspace, publication):
            raise CaseRecoveryRequired("archived runs exist for this publication; recovery is required")
        if dry_run:
            return "dry_run"
        payload = (json.dumps(_initial_state(publication), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _write_exclusive_state(root, payload)
        return "created"
    finally:
        os.close(lock_fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace-root", help="explicit case directory below this checkout's workspace; defaults to workspace/<publication-number>")
    parser.add_argument("--publication-number", required=True, help="canonical CN A publication number")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="validate and preview without creating the state")
    mode.add_argument("--resolve-only", action="store_true", help="print the absolute case root without creating or inspecting case state")
    args = parser.parse_args(argv)
    try:
        root = resolve_case_root(args.publication_number, args.workspace_root)
        if args.resolve_only:
            print(root)
            return 0
        status = initialize_case(root, args.publication_number, dry_run=args.dry_run)
    except CaseRecoveryRequired as exc:
        print(f"WORKFLOW_CASE_RECOVERY_REQUIRED: {exc}")
        return RECOVERY_EXIT
    except (CaseInitError, OSError, ValueError) as exc:
        print(f"WORKFLOW_CASE_INIT_FAILED: {exc}")
        return 1
    if status == "dry_run":
        print(f"WORKFLOW_CASE_DRY_RUN: would initialize {root}")
    else:
        print(f"WORKFLOW_CASE_INITIALIZED: {root / STATE_NAME}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
