#!/usr/bin/env python3
"""Register one immutable single-document Fetch attempt before dispatch.

The coordinator supplies the document classification and its exact source
pointer.  This helper derives the Fetch namespace and attempt-local paths,
creates the attempt directory, and commits the task, attempt, and running
marker in one state transaction.  It never scans a directory, resolves a
publication from a filename, calls a provider, or reads a substitute source.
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
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = (ROOT / "workspace").resolve()
UPDATER_SPEC = importlib.util.spec_from_file_location(
    "start_fetch_attempt_workflow_state", ROOT / "scripts" / "update_workflow_state.py"
)
assert UPDATER_SPEC and UPDATER_SPEC.loader
UPDATER = importlib.util.module_from_spec(UPDATER_SPEC)
UPDATER_SPEC.loader.exec_module(UPDATER)
SECURITY_SPEC = importlib.util.spec_from_file_location(
    "start_fetch_attempt_security", ROOT / "scripts" / "reply_security.py"
)
assert SECURITY_SPEC and SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(SECURITY_SPEC)
SECURITY_SPEC.loader.exec_module(SECURITY)


ATTEMPT_RE = re.compile(r"^attempt_(\d{3})$")
PUBLICATION_RE = re.compile(r"^[A-Z]{2}[0-9]{1,15}[A-Z][0-9]?$")
SUPPORT_DOC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
STAGED_PATENT_PDF_RE = re.compile(r"^manual_inputs/patent_pdf/([0-9a-f]{64})\.pdf$")
STAGED_SUPPORT_RE = re.compile(
    r"^manual_inputs/review_support_document/([0-9a-f]{64})\.[a-z0-9]{1,10}$"
)
FETCH_MODES = frozenset({"target_patent", "comparative_docs", "review_support_document"})
FETCH_INPUT_ORIGINS = frozenset({"screen_selected", "user_publication_id", "user_local_pdf"})
TERMINAL_ATTEMPT_STATUSES = frozenset({"failed", "interrupted", "completed", "late_completed", "superseded"})
STABLE_TASK_FIELDS = frozenset({"mode", "publication_number", "doc_id", "doc_type", "support_doc_id"})


class FetchStartError(ValueError):
    """The requested Fetch registration is invalid or conflicts with state."""


def _clean(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FetchStartError(f"{label} must be a non-empty string")
    if "\x00" in value or any(ord(char) < 32 for char in value):
        raise FetchStartError(f"{label} contains a control character")
    return value.strip()


def _normalise_publication(value: object, label: str = "publication_number") -> str:
    raw = _clean(value, label)
    normalized = re.sub(r"[\s.\-]+", "", raw.upper())
    if PUBLICATION_RE.fullmatch(normalized) is None:
        raise FetchStartError(f"{label} is not a canonical publication number")
    return normalized


def _normalise_attempt_id(value: object) -> str:
    attempt_id = _clean(value, "attempt_id")
    if ATTEMPT_RE.fullmatch(attempt_id) is None:
        raise FetchStartError("attempt_id must match attempt_NNN")
    return attempt_id


def _token(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _state_path(value: Path) -> Path:
    path = Path(value)
    if (
        not path.is_absolute()
        or path.name != "workflow_state.json"
        or path.is_symlink()
        or any(part in {".", ".."} for part in path.parts)
    ):
        raise FetchStartError("state must be an absolute non-symlink workflow_state.json")
    # Case roots are checkout-local.  The caller may supply external files as
    # explicit imported inputs, but a state path outside this checkout's
    # ``workspace/<case>`` would recreate the directory-mixing bug this
    # bootstrap is meant to prevent.  Do this before recovery reads, since a
    # recovery read can create a journal or repair an interrupted replacement.
    if WORKSPACE.is_symlink() or not WORKSPACE.is_dir():
        raise FetchStartError("checkout workspace directory is missing or unsafe")
    if not path.parent.is_dir() or path.parent.is_symlink():
        raise FetchStartError("state parent must be a regular case directory")
    try:
        workspace = WORKSPACE.resolve(strict=True)
        case_root = path.parent.resolve(strict=True)
    except OSError as exc:
        raise FetchStartError("state parent is unreadable") from exc
    if case_root.parent != workspace:
        raise FetchStartError("state must be below this checkout workspace/<case>")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise FetchStartError("workflow state is unreadable") from exc
    if resolved.parent != path.parent.resolve(strict=True):
        raise FetchStartError("state must resolve inside its case directory")
    try:
        payload, _mode = UPDATER.read_recovered_state(resolved)
        state = json.loads(payload.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise FetchStartError(f"state is unreadable: {exc}") from exc
    if not isinstance(state, dict):
        raise FetchStartError("workflow state must be an object")
    return resolved


def _relative_path(root: Path, value: object, label: str) -> tuple[str, Path]:
    relative = _clean(value, label)
    path = Path(relative)
    if path.is_absolute() or "\\" in relative or any(part in {"", ".", ".."} for part in path.parts):
        raise FetchStartError(f"{label} must be a safe case-relative path")
    current = root
    for part in path.parts:
        current /= part
        if current.is_symlink():
            raise FetchStartError(f"{label} contains an untrusted symlink")
    resolved = (root / path).resolve(strict=False)
    try:
        resolved.relative_to(root.resolve(strict=True))
    except ValueError as exc:
        raise FetchStartError(f"{label} escapes workspace_root") from exc
    return relative, resolved


def _regular_file(root: Path, relative: str, label: str) -> Path:
    _relative, path = _relative_path(root, relative, label)
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise FetchStartError(f"{label} does not exist") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise FetchStartError(f"{label} must be a unique regular file")
    return path


def _sha256(path: Path, label: str) -> str:
    try:
        before = path.stat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise FetchStartError(f"{label} must be a unique regular file")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        after = path.stat()
    except OSError as exc:
        raise FetchStartError(f"{label} is unreadable") from exc
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_nlink) != (
        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_nlink
    ):
        raise FetchStartError(f"{label} changed while reading")
    return digest


def _staged_source(root: Path, relative: object, *, kind: str, expected_sha: str | None = None) -> tuple[str, Path, str]:
    path_relative, path = _relative_path(root, relative, "source_path")
    pattern = STAGED_PATENT_PDF_RE if kind == "patent_pdf" else STAGED_SUPPORT_RE
    match = pattern.fullmatch(path_relative)
    if match is None:
        raise FetchStartError(
            "source_path must be the exact content-addressed staged path returned by prepare_manual_input"
        )
    _regular_file(root, path_relative, "source_path")
    actual = _sha256(path, "source_path")
    declared = expected_sha if expected_sha is not None else match.group(1)
    if SHA256_RE.fullmatch(declared) is None:
        raise FetchStartError("source_sha256 must be a SHA-256")
    if actual != declared or actual != match.group(1):
        raise FetchStartError("source_path SHA-256 does not match its content-addressed name")
    if kind == "patent_pdf":
        try:
            if path.read_bytes()[:5] != b"%PDF-":
                raise FetchStartError("local_pdf_path must contain a real PDF")
        except OSError as exc:
            raise FetchStartError("local_pdf_path is unreadable") from exc
    return path_relative, path, actual


def _task_info_identity(root: Path) -> str:
    path = _regular_file(root, "task_info.json", "task_info.json")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FetchStartError("comparative Fetch requires readable task_info.json") from exc
    if not isinstance(payload, dict):
        raise FetchStartError("task_info.json must be a JSON object")
    return _normalise_publication(payload.get("publication_number"), "task_info.json publication_number")


def _next_attempt_id(task: object) -> str:
    if task is None:
        return "attempt_001"
    if not isinstance(task, dict):
        raise FetchStartError("existing Fetch task is invalid")
    attempts = task.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        raise FetchStartError("existing Fetch task has no attempts array")
    numbers: list[int] = []
    for item in attempts:
        value = item.get("attempt_id") if isinstance(item, dict) else None
        match = ATTEMPT_RE.fullmatch(value) if isinstance(value, str) else None
        if match is None:
            raise FetchStartError("existing Fetch task has an invalid attempt_id")
        numbers.append(int(match.group(1)))
    next_number = max(numbers) + 1
    if next_number > 999:
        raise FetchStartError("Fetch task has no safe next attempt_id")
    return f"attempt_{next_number:03d}"


def _validate_existing_task(task: object, metadata: dict[str, Any], attempt_id: str) -> None:
    if not isinstance(task, dict):
        raise FetchStartError("existing Fetch task is invalid")
    if task.get("agent") != "fetch":
        raise FetchStartError("task key is already owned by another agent")
    if task.get("selected_attempt") is not None or task.get("status") not in {"failed", "interrupted"}:
        raise FetchStartError("Fetch task is already running, selected, or not restartable")
    attempts = task.get("attempts")
    if not isinstance(attempts, list) or not attempts or any(
        not isinstance(item, dict) or item.get("status") not in TERMINAL_ATTEMPT_STATUSES for item in attempts
    ):
        raise FetchStartError("existing Fetch task has an unreconciled attempt")
    if _next_attempt_id(task) != attempt_id:
        raise FetchStartError(f"attempt_id must be next safe id {_next_attempt_id(task)}")
    for field, value in metadata.items():
        if field not in STABLE_TASK_FIELDS:
            continue
        if field in task and task.get(field) != value:
            raise FetchStartError(f"Fetch task {field} is immutable")
    if any(field in metadata and field in STABLE_TASK_FIELDS and field not in task for field in metadata):
        raise FetchStartError("existing Fetch task lacks immutable source registration")


def _stable_task_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Keep only identity fields on the logical task.

    Source origin and source pointers belong to each immutable attempt.  This
    lets an explicitly registered retry move from a failed local PDF to a new
    online publication attempt without making historical task-level metadata
    disagree with the new attempt.
    """
    return {field: metadata[field] for field in STABLE_TASK_FIELDS if field in metadata}


def _validate_target_pointer(state: dict[str, Any], publication: str) -> None:
    pointer = state.get("target_patent")
    if not isinstance(pointer, dict):
        raise FetchStartError("target_patent pointer is missing")
    declared = pointer.get("publication_number")
    if declared is None:
        raise FetchStartError("target_patent publication_number is missing")
    if _normalise_publication(declared, "state target_patent publication_number") != publication:
        raise FetchStartError("target publication_number does not match state target_patent")
    if any(pointer.get(field) is not None for field in ("selected_f_attempt", "selected_result_file", "selected_fulltext_file")):
        raise FetchStartError("target_patent already has a selected Fetch attempt")
    tasks = state.get("tasks")
    target_task = tasks.get("target_patent") if isinstance(tasks, dict) else None
    if isinstance(target_task, dict) and target_task.get("selected_attempt") is not None:
        raise FetchStartError("target_patent task already has a selected Fetch attempt")


def _context(
    root: Path,
    state: dict[str, Any],
    *,
    mode: str,
    attempt_id: str,
    metadata: dict[str, Any],
    input_files: list[str],
) -> dict[str, Any]:
    if mode == "target_patent":
        family = "target_patent"
        task_key = "target_patent"
    elif mode == "comparative_docs":
        doc_id = metadata["doc_id"]
        family = f"fetch_{doc_id}"
        task_key = family
    else:
        support_doc_id = metadata["support_doc_id"]
        family = f"fetch_support_{support_doc_id}"
        task_key = family
    attempt_dir = f"attempts/{family}/{attempt_id}"
    return {
        "task_id": state.get("task_id"),
        "mode": mode,
        "task_key": task_key,
        "attempt_id": attempt_id,
        "attempt_dir": attempt_dir,
        "attempt_dir_path": str((root / attempt_dir).resolve()),
        "output_file": f"{attempt_dir}/result.json",
        "output_file_path": str((root / attempt_dir / "result.json").resolve()),
        "input_files": list(input_files),
        "input_file_paths": [str((root / item).resolve()) for item in input_files],
        "artifact_files": [],
        "artifact_file_paths": [],
        # Runtime binding and capability gates are intentionally completed by
        # the coordinator after this registration.  Returning the same keys
        # as prepare_agent_dispatch keeps this handoff envelope stable while
        # making those pre-dispatch values explicit.
        "runtime_task_id": None,
        "runtime_generation": None,
        "required_tools": [],
        "available_tools": None,
        "missing_tools": [],
        "candidate_file": f"{attempt_dir}/candidate.md",
        "candidate_file_path": str((root / attempt_dir / "candidate.md").resolve()),
        "fulltext_output_file": f"{attempt_dir}/fulltext.md",
        "fulltext_output_file_path": str((root / attempt_dir / "fulltext.md").resolve()),
        **metadata,
    }


def _build_registration(
    state_path: Path,
    state: dict[str, Any],
    *,
    expected_revision: int,
    attempt_id: str,
    mode: str,
    publication_number: str | None,
    doc_id: str | None,
    input_origin: str | None,
    local_pdf_path: str | None,
    batch_id: str | None,
    d_result_file: str | None,
    source_round_id: str | None,
    search_goal: str | None,
    support_doc_id: str | None,
    title: str | None,
    source_path: str | None,
    source_sha256: str | None,
) -> tuple[dict[str, Any], list[Path]]:
    if type(expected_revision) is not int or expected_revision < 0:
        raise FetchStartError("expected_revision must be a non-negative integer")
    if state.get("revision") != expected_revision:
        raise FetchStartError(f"expected revision {expected_revision}, found {state.get('revision')!r}")
    if mode not in FETCH_MODES:
        raise FetchStartError(f"unsupported Fetch mode: {mode}")

    root = state_path.parent
    input_files: list[str] = []
    metadata: dict[str, Any]
    if mode == "target_patent":
        if publication_number is None:
            raise FetchStartError("target_patent requires explicit publication_number")
        publication = _normalise_publication(publication_number)
        _validate_target_pointer(state, publication)
        # ``doc_id`` is the Fetch result identity alias for the target
        # publication.  Keep it in the registration so the returned startup
        # envelope and the read-only dispatcher projection expose the same
        # fields without coordinator-side reconstruction.
        metadata = {"mode": mode, "publication_number": publication, "doc_id": publication}
        if local_pdf_path is not None:
            source, _path, _digest = _staged_source(root, local_pdf_path, kind="patent_pdf")
            metadata["local_pdf_path"] = source
            input_files.append(source)
        if doc_id is not None or input_origin is not None or batch_id is not None or d_result_file is not None:
            raise FetchStartError("target_patent received comparative-only source arguments")
    elif mode == "comparative_docs":
        if doc_id is None:
            raise FetchStartError("comparative_docs requires explicit doc_id")
        normalized_doc_id = _normalise_publication(doc_id, "doc_id")
        if input_origin not in FETCH_INPUT_ORIGINS:
            raise FetchStartError("comparative_docs requires a valid input_origin")
        task_id = _task_info_identity(root)
        # The comparative result contract binds task_id to this exact input;
        # keep the dependency in the immutable attempt input list.
        input_files.append("task_info.json")
        if input_origin == "user_local_pdf":
            if local_pdf_path is None or batch_id is not None or d_result_file is not None:
                raise FetchStartError("user_local_pdf requires local_pdf_path and null batch/d_result pointers")
            local_source, _path, _digest = _staged_source(root, local_pdf_path, kind="patent_pdf")
            input_files.append(local_source)
        elif input_origin == "screen_selected":
            if not batch_id or not d_result_file or local_pdf_path is not None:
                raise FetchStartError("screen_selected requires batch_id/d_result_file and no local_pdf_path")
            if source_round_id is None or search_goal is None:
                raise FetchStartError("screen_selected requires source_round_id and search_goal")
            d_result, _path = _relative_path(root, d_result_file, "d_result_file")
            d_result_path = _regular_file(root, d_result, "d_result_file")
            try:
                screen_payload = json.loads(d_result_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise FetchStartError("screen_selected d_result_file is unreadable") from exc
            queues = [
                item
                for name in ("need_fulltext", "optional_fulltext")
                for item in (screen_payload.get(name, []) if isinstance(screen_payload, dict) else [])
                if isinstance(item, dict)
            ]
            expected_queue = {
                "doc_id": normalized_doc_id,
                "doc_type": "patent",
                "source_round_id": _clean(source_round_id, "source_round_id"),
                "search_goal": _clean(search_goal, "search_goal"),
                "d_result_file": d_result,
            }
            if sum(all(item.get(key) == value for key, value in expected_queue.items()) for item in queues) != 1:
                raise FetchStartError("screen_selected candidate is not uniquely bound to d_result_file")
            input_files.append(d_result)
        else:
            if local_pdf_path is not None or batch_id is not None or d_result_file is not None:
                raise FetchStartError("user_publication_id requires null source pointers")
        metadata = {
            "mode": mode,
            "doc_id": normalized_doc_id,
            "doc_type": "patent",
            "source_round_id": _clean(source_round_id, "source_round_id") if source_round_id is not None else "user_provided",
            "search_goal": _clean(search_goal, "search_goal") if search_goal is not None else "user_provided",
            "input_origin": input_origin,
            "batch_id": batch_id if input_origin == "screen_selected" else None,
            "d_result_file": d_result if input_origin == "screen_selected" else None,
        }
        if input_origin == "user_local_pdf":
            metadata["local_pdf_path"] = input_files[-1]
        metadata["task_id"] = task_id
    else:
        if support_doc_id is None or SUPPORT_DOC_ID_RE.fullmatch(support_doc_id) is None:
            raise FetchStartError("review_support_document requires a lowercase safe support_doc_id")
        if title is None:
            raise FetchStartError("review_support_document requires title")
        if source_path is None or source_sha256 is None:
            raise FetchStartError("review_support_document requires source_path and source_sha256")
        source, _path, digest = _staged_source(
            root, source_path, kind="review_support_document", expected_sha=source_sha256
        )
        metadata = {
            "mode": mode,
            "support_doc_id": support_doc_id,
            "title": _clean(title, "title"),
            "source_type": "user_provided",
            "source_path": source,
            "source_sha256": digest,
            "classification": "review_support",
        }
        input_files.append(source)
        if any(value is not None for value in (publication_number, doc_id, input_origin, local_pdf_path, batch_id, d_result_file, source_round_id, search_goal)):
            raise FetchStartError("review_support_document received non-support source arguments")

    context = _context(root, state, mode=mode, attempt_id=attempt_id, metadata=metadata, input_files=input_files)
    context.update({
        "status": "registered",
        "agent": "fetch",
        "workspace_root": str(root.resolve()),
        "state_file": str(state_path),
    })
    if mode == "comparative_docs":
        context["doc_task"] = {
            "doc_id": metadata["doc_id"],
            "doc_type": metadata["doc_type"],
            "source_round_id": metadata["source_round_id"],
            "search_goal": metadata["search_goal"],
            "input_origin": metadata["input_origin"],
            "batch_id": metadata["batch_id"],
            "d_result_file": metadata["d_result_file"],
            **({"local_pdf_path": metadata["local_pdf_path"]} if "local_pdf_path" in metadata else {}),
        }
    elif mode == "review_support_document":
        context["review_support_task"] = {
            "support_doc_id": metadata["support_doc_id"],
            "title": metadata["title"],
            "source_type": metadata["source_type"],
            "source_path": metadata["source_path"],
            "source_sha256": metadata["source_sha256"],
            "classification": metadata["classification"],
        }
    tasks = state.get("tasks")
    running = state.get("running_tasks")
    if not isinstance(tasks, dict) or not isinstance(running, list) or any(not isinstance(item, dict) for item in running):
        raise FetchStartError("workflow state tasks/running_tasks are invalid")
    task = tasks.get(context["task_key"])
    next_id = _next_attempt_id(task)
    if next_id != attempt_id:
        raise FetchStartError(f"attempt_id must be next safe id {next_id}")
    if any(item.get("task_key") == context["task_key"] for item in running):
        raise FetchStartError("Fetch task already has a running marker")
    if task is not None:
        _validate_existing_task(task, metadata, attempt_id)

    attempt_metadata = dict(metadata)
    attempt_metadata.pop("task_id", None)
    attempt = {
        **attempt_metadata,
        "attempt_id": attempt_id,
        "status": "running",
        "attempt_dir": context["attempt_dir"],
        "output_file": context["output_file"],
        "input_files": list(input_files),
        "artifact_files": [],
        "candidate_file": context["candidate_file"],
        "fulltext_output_file": context["fulltext_output_file"],
    }
    marker = {
        "task_key": context["task_key"],
        "agent": "fetch",
        "attempt_id": attempt_id,
        "attempt_dir": context["attempt_dir"],
        "output_file": context["output_file"],
        "input_files": list(input_files),
        "status": "running",
    }
    created: list[Path] = []
    token = _token(context["task_key"])

    def build_operations(locked: dict[str, Any]) -> list[dict[str, Any]]:
        # Rebuild all business checks against the locked state.  The initial
        # read is only a fast failure; this callback is the atomic authority.
        if locked.get("revision") != expected_revision:
            raise FetchStartError(f"expected revision {expected_revision}, found {locked.get('revision')!r}")
        if mode == "target_patent":
            _validate_target_pointer(locked, metadata["publication_number"])
        locked_tasks = locked.get("tasks")
        locked_running = locked.get("running_tasks")
        if not isinstance(locked_tasks, dict) or not isinstance(locked_running, list) or any(not isinstance(item, dict) for item in locked_running):
            raise FetchStartError("workflow state tasks/running_tasks are invalid")
        current = locked_tasks.get(context["task_key"])
        if _next_attempt_id(current) != attempt_id:
            raise FetchStartError(f"attempt_id must be next safe id {_next_attempt_id(current)}")
        if any(item.get("task_key") == context["task_key"] for item in locked_running):
            raise FetchStartError("Fetch task already has a running marker")
        if current is not None:
            _validate_existing_task(current, metadata, attempt_id)
        if current is None:
            task_value = {
                "agent": "fetch",
                **_stable_task_metadata(metadata),
                "status": "running",
                "selected_attempt": None,
                "attempts": [attempt],
            }
            operations: list[dict[str, Any]] = [{"op": "add", "path": f"/tasks/{token}", "value": task_value}]
        else:
            operations = [
                {"op": "add", "path": f"/tasks/{token}/attempts/-", "value": attempt},
                {"op": "replace", "path": f"/tasks/{token}/status", "value": "running"},
            ]
        create_attempt_dir(root, context["attempt_dir"], created)
        operations.append({"op": "add", "path": "/running_tasks/-", "value": marker})
        return operations

    committed = False
    try:
        revision = UPDATER.update_state_checked(state_path, expected_revision, build_operations)
        committed = True
    finally:
        if not committed:
            for relative in reversed(created):
                try:
                    SECURITY.remove_directory(root, relative, "Fetch attempt directory")
                except (OSError, SECURITY.SecurityError):
                    pass

    context["revision"] = revision
    return context, created


def start_attempt(
    state_value: Path,
    expected_revision: int,
    attempt_id: str,
    mode: str,
    *,
    publication_number: str | None = None,
    doc_id: str | None = None,
    input_origin: str | None = None,
    local_pdf_path: str | None = None,
    batch_id: str | None = None,
    d_result_file: str | None = None,
    source_round_id: str | None = None,
    search_goal: str | None = None,
    support_doc_id: str | None = None,
    title: str | None = None,
    source_path: str | None = None,
    source_sha256: str | None = None,
) -> dict[str, Any]:
    state_path = _state_path(Path(state_value))
    payload, _mode = UPDATER.read_recovered_state(state_path)
    state = json.loads(payload.decode("utf-8"))
    attempt_id = _normalise_attempt_id(attempt_id)
    context, _created = _build_registration(
        state_path,
        state,
        expected_revision=expected_revision,
        attempt_id=attempt_id,
        mode=mode,
        publication_number=publication_number,
        doc_id=doc_id,
        input_origin=input_origin,
        local_pdf_path=local_pdf_path,
        batch_id=batch_id,
        d_result_file=d_result_file,
        source_round_id=source_round_id,
        search_goal=search_goal,
        support_doc_id=support_doc_id,
        title=title,
        source_path=source_path,
        source_sha256=source_sha256,
    )
    return context


def create_attempt_dir(root: Path, relative: str, created: list[Path] | None = None) -> Path:
    try:
        return SECURITY.make_directory(root, relative, exist_ok=False, created=created)
    except FileExistsError as exc:
        raise FetchStartError("attempt_dir already exists") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--expected-revision", required=True, type=int)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--mode", required=True, choices=sorted(FETCH_MODES))
    parser.add_argument("--publication-number")
    parser.add_argument("--doc-id")
    parser.add_argument("--input-origin", choices=sorted(FETCH_INPUT_ORIGINS))
    parser.add_argument("--local-pdf-path")
    parser.add_argument("--batch-id")
    parser.add_argument("--d-result-file")
    parser.add_argument("--source-round-id")
    parser.add_argument("--search-goal")
    parser.add_argument("--support-doc-id")
    parser.add_argument("--title")
    parser.add_argument("--source-path")
    parser.add_argument("--source-sha256")
    try:
        args = parser.parse_args(argv)
        result = start_attempt(
            args.state,
            args.expected_revision,
            args.attempt_id,
            args.mode,
            publication_number=args.publication_number,
            doc_id=args.doc_id,
            input_origin=args.input_origin,
            local_pdf_path=args.local_pdf_path,
            batch_id=args.batch_id,
            d_result_file=args.d_result_file,
            source_round_id=args.source_round_id,
            search_goal=args.search_goal,
            support_doc_id=args.support_doc_id,
            title=args.title,
            source_path=args.source_path,
            source_sha256=args.source_sha256,
        )
    except (OSError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
