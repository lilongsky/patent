#!/usr/bin/env python3
"""Atomically apply one restricted patch transaction to workflow_state.json."""

from __future__ import annotations

import argparse
import base64
import copy
import errno
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import secrets
import stat
import sys
import warnings
from pathlib import Path
from collections.abc import Callable
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = (ROOT / "workspace").resolve()
_SECURITY_SPEC = importlib.util.spec_from_file_location(
    "workflow_state_reply_security", ROOT / "scripts" / "reply_security.py"
)
assert _SECURITY_SPEC and _SECURITY_SPEC.loader
REPLY_SECURITY = importlib.util.module_from_spec(_SECURITY_SPEC)
_SECURITY_SPEC.loader.exec_module(REPLY_SECURITY)
_PROVENANCE_SPEC = importlib.util.spec_from_file_location(
    "workflow_paper_provenance_rejection",
    ROOT / "scripts" / "paper_provenance_rejection.py",
)
assert _PROVENANCE_SPEC and _PROVENANCE_SPEC.loader
PAPER_PROVENANCE = importlib.util.module_from_spec(_PROVENANCE_SPEC)
_PROVENANCE_SPEC.loader.exec_module(PAPER_PROVENANCE)
_V7_SPEC = importlib.util.spec_from_file_location(
    "workflow_state_contract_v7", ROOT / "scripts" / "workflow_v7.py"
)
assert _V7_SPEC and _V7_SPEC.loader
WORKFLOW_V7 = importlib.util.module_from_spec(_V7_SPEC)
_V7_SPEC.loader.exec_module(WORKFLOW_V7)
_MATERIAL_SPEC = importlib.util.spec_from_file_location(
    "workflow_state_material_intake", ROOT / "scripts" / "material_intake.py"
)
assert _MATERIAL_SPEC and _MATERIAL_SPEC.loader
MATERIAL_INTAKE = importlib.util.module_from_spec(_MATERIAL_SPEC)
_MATERIAL_SPEC.loader.exec_module(MATERIAL_INTAKE)
_BUDGET_SPEC = importlib.util.spec_from_file_location(
    "workflow_state_budget_v7", ROOT / "scripts" / "workflow_v7_budget.py"
)
assert _BUDGET_SPEC and _BUDGET_SPEC.loader
V7_BUDGET = importlib.util.module_from_spec(_BUDGET_SPEC)
_BUDGET_SPEC.loader.exec_module(V7_BUDGET)
_GAP_SPEC = importlib.util.spec_from_file_location(
    "workflow_state_gap_v7", ROOT / "scripts" / "workflow_v7_gap.py"
)
assert _GAP_SPEC and _GAP_SPEC.loader
V7_GAP = importlib.util.module_from_spec(_GAP_SPEC)
_GAP_SPEC.loader.exec_module(V7_GAP)
REPLY_STAGE_TASK_ROOT_RE = re.compile(
    r"^/tasks/(?:(?:amendment-review|reply-review-precheck|reply-review|reply)(?:~1|:)oa_\d{2}"
    r"|case-document(?:~1|:)oa_\d{2}(?:~1|:)[a-z][a-z0-9_]*"
    r"|reply-feature(?:~1|:)oa_\d{2}"
    r"|reply-compare(?:~1|:)oa_\d{2}(?:~1|:)[A-Za-z0-9._:-]+"
    r"|reply-judge(?:~1|:)oa_\d{2})$"
)
RECOVERY_MARKER_FIELD = "recovery_marker"
FETCH_VALIDATION_REJECTION_FIELD = "fetch_validation_rejection"
REPORT_ROLE_RECOVERY_FAILURE_FIELD = "report_role_recovery_failure"
REPORT_ROLE_RECOVERY_REASON = "role_alias_unrecoverable"
REPLY_V1_TASK_KEY_RE = re.compile(
    r"^(?:(?:amendment-review|reply-review-precheck|reply-review|reply):oa_\d{2}"
    r"|case-document:oa_\d{2}:[a-z][a-z0-9_]*"
    r"|reply-feature:oa_\d{2}"
    r"|reply-compare:oa_\d{2}:[A-Za-z0-9._:-]+"
    r"|reply-judge:oa_\d{2})$"
)
REPLY_ROUND_ROOT_RE = re.compile(r"^/reply_rounds/oa_\d{2}_reply$")
REPLY_ROUND_INITIAL_STATUSES = {"awaiting_input", "input_ready"}
REPLY_ROUND_PROTECTED_STATUSES = {
    "amendment_reviewed", "reply_prechecked", "reply_reviewed", "drafted", "completed", "blocked", "awaiting_full_review",
}
REPLY_ROUND_SELECTED_POINTERS = (
    "selected_case_documents", "selected_amendment_review", "selected_reply_precheck",
    "selected_reply_review", "selected_reply", "selected_evidence_recheck",
)
REPLY_ROUND_IDENTITY_FIELDS = frozenset({
    "notice_round", "application_number", "input_manifest_file", "input_manifest_sha256",
    "input_manifest_snapshot_file", "oa_task_info_file", "oa_task_info_sha256",
    "oa_task_info_snapshot_file", "oa_citations_file", "oa_citations_sha256",
    "oa_citations_snapshot_file",
    "full_review_handoff",
})
REPLY_ATTEMPT_METADATA_FIELDS = frozenset({
    "result_sha256",
})
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ATTEMPT_ID_RE = re.compile(r"^attempt_(\d{3})$")
MANUAL_ACCEPT_COPY_SCOPES = frozenset({"retry_limit", "attempt_copy", "manual_accept"})
VALIDATOR_REVALIDATION_SCOPE = frozenset({"validator_revalidation"})
PRELAUNCH_SUPERSESSION_SCOPES = frozenset({"attempt_supersession", "contract_correction"})
RECOVERY_VERSION = 1
RUNTIME_BINDING_FIELDS = ("runtime_task_id", "runtime_generation")
HISTORY_DISPATCH_FIELDS = (
    "history_dispatch_version",
    "historical_trigger",
    "historical_query",
)
# Review-support Fetches share the ``fetch_`` prefix but have a separate
# namespace and source contract; only publication Fetch task keys are
# comparative_docs here.
COMPARATIVE_FETCH_TASK_RE = re.compile(r"^fetch_(?!NPL_|support_).+$")
FETCH_INPUT_ORIGINS = frozenset({
    "screen_selected", "user_publication_id", "user_local_pdf",
})
TERMINAL_ATTEMPT_STATUSES = frozenset({
    "completed", "failed", "interrupted", "late_completed", "superseded",
})
_NO_STATE_CHANGE = object()


class StateRecoveryError(OSError):
    """The state transaction cannot be safely committed or recovered."""


def pointer_parts(pointer: str) -> list[str]:
    if not pointer.startswith("/") or pointer == "/":
        raise ValueError(f"invalid JSON Pointer: {pointer!r}")
    parts = pointer[1:].split("/")
    if any("~" in part.replace("~0", "").replace("~1", "") for part in parts):
        raise ValueError(f"invalid JSON Pointer escape: {pointer!r}")
    return [part.replace("~1", "/").replace("~0", "~") for part in parts]


def list_index(token: str, size: int, *, allow_end: bool = False) -> int:
    if allow_end and token == "-":
        return size
    if not token.isdigit() or (len(token) > 1 and token.startswith("0")):
        raise ValueError(f"invalid array index: {token!r}")
    index = int(token)
    if index >= size + allow_end:
        raise ValueError(f"array index out of range: {index}")
    return index


def parent_for(document: Any, pointer: str) -> tuple[Any, str]:
    parts = pointer_parts(pointer)
    parent = document
    for token in parts[:-1]:
        if isinstance(parent, dict):
            if token not in parent:
                raise ValueError(f"path does not exist: {pointer!r}")
            parent = parent[token]
        elif isinstance(parent, list):
            parent = parent[list_index(token, len(parent))]
        else:
            raise ValueError(f"path is not a container: {pointer!r}")
    return parent, parts[-1]


def apply_operations(state: dict[str, Any], operations: object) -> None:
    if not isinstance(operations, list) or not operations:
        raise ValueError("operations must be a non-empty JSON array of add/replace/remove patches")

    for operation in operations:
        if not isinstance(operation, dict):
            raise ValueError("each operation must be an object")
        action = operation.get("op")
        pointer = operation.get("path")
        if action not in {"add", "replace", "remove"} or not isinstance(pointer, str):
            raise ValueError("operations require op=add|replace|remove and a JSON Pointer path")
        if pointer == "/revision" or pointer.startswith("/revision/"):
            raise ValueError("revision is managed by the helper")

        parent, key = parent_for(state, pointer)
        if isinstance(parent, dict):
            if action == "remove":
                if key not in parent:
                    raise ValueError(f"path does not exist: {pointer!r}")
                del parent[key]
            else:
                if "value" not in operation:
                    raise ValueError(f"{action} requires value")
                if action == "replace" and key not in parent:
                    raise ValueError(f"path does not exist: {pointer!r}")
                parent[key] = operation["value"]
        elif isinstance(parent, list):
            index = list_index(key, len(parent), allow_end=action == "add")
            if action == "add":
                if "value" not in operation:
                    raise ValueError("add requires value")
                parent.insert(index, operation["value"])
            elif action == "replace":
                if "value" not in operation:
                    raise ValueError("replace requires value")
                parent[index] = operation["value"]
            else:
                del parent[index]
        else:
            raise ValueError(f"path is not a container: {pointer!r}")


def _validate_pending_gap_route_projection(state: dict[str, Any]) -> None:
    """Reject a new-profile pending-search state without a source route.

    This is deliberately narrower than the workflow validator.  It only
    prevents the state transition that made ``search_work_pending=true``
    persist with no route at all; route shape and source semantics remain the
    validator's responsibility.  Checking the projected state allows one
    patch transaction to add a route and set the pending flag, and also lets
    an existing invalid checkpoint be repaired atomically.
    """
    contract_version = state.get("contract_version")
    if type(contract_version) is not int or contract_version < 5:
        return
    if state.get("search_work_pending") is not True:
        return
    routes = state.get("gap_source_routes")
    if not isinstance(routes, dict) or not routes:
        raise ValueError(
            "GAP_SOURCE_ROUTE_REQUIRED: contract>=5 projected "
            "search_work_pending=true requires a non-empty gap_source_routes object"
        )


def json_pointer_token(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _normalize_system_alias(path: Path) -> Path:
    """Normalize macOS's fixed /var and /tmp aliases without following workspace links."""
    path = Path(path)
    if not path.is_absolute() or len(path.parts) < 2 or path.parts[1] not in {"var", "tmp"}:
        return path
    alias = Path(os.sep) / path.parts[1]
    try:
        target = (alias.parent / os.readlink(alias)).absolute()
    except OSError:
        return path
    if target not in {Path("/private/var"), Path("/private/tmp")}:
        return path
    return target.joinpath(*path.parts[2:])


def _directory_flags() -> int:
    return os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _file_flags() -> int:
    return os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _open_state_parent(state_path: Path) -> int:
    parent = _normalize_system_alias(Path(state_path).parent)
    if not parent.is_absolute():
        raise ValueError("workflow state path must be absolute")
    parts = parent.parts[1:]
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("workflow state parent path is invalid")
    current = os.open(os.sep, _directory_flags())
    try:
        for part in parts:
            try:
                child = os.open(part, _directory_flags(), dir_fd=current)
            except OSError as exc:
                if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                    raise ValueError("workflow state parent is not a trusted directory") from exc
                raise
            os.close(current)
            current = child
        return current
    except Exception:
        os.close(current)
        raise


def _verify_parent_path(state_path: Path, parent_fd: int) -> None:
    current_fd = _open_state_parent(state_path)
    try:
        expected = os.fstat(parent_fd)
        actual = os.fstat(current_fd)
        if (
            not stat.S_ISDIR(expected.st_mode)
            or not stat.S_ISDIR(actual.st_mode)
            or (expected.st_dev, expected.st_ino) != (actual.st_dev, actual.st_ino)
        ):
            raise ValueError("workflow state parent changed during update")
    except OSError as exc:
        raise ValueError("workflow state parent changed during update") from exc
    finally:
        os.close(current_fd)


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink)


def _read_state_at(parent_fd: int, state_name: str) -> tuple[bytes, int]:
    return _read_regular_at(parent_fd, state_name, "workflow state")


def _new_temp(parent_fd: int, prefix: str, suffix: str) -> tuple[int, str]:
    for _ in range(32):
        name = f"{prefix}{secrets.token_hex(12)}{suffix}"
        try:
            descriptor = os.open(
                name,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_CLOEXEC", 0),
                0o600,
                dir_fd=parent_fd,
            )
            return descriptor, name
        except FileExistsError:
            continue
    raise OSError("could not allocate a private workflow-state temporary file")


def _write_temp(parent_fd: int, prefix: str, data: bytes, mode: int) -> str:
    descriptor, name = _new_temp(parent_fd, prefix, ".tmp")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            _fsync(handle.fileno())
    except Exception:
        try:
            os.unlink(name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        raise
    return name


def _unlink_at(parent_fd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=parent_fd)
    except FileNotFoundError:
        pass


def _fsync(descriptor: int) -> None:
    while True:
        try:
            os.fsync(descriptor)
            return
        except InterruptedError:
            continue


def _sync_directory(parent_fd: int) -> None:
    _fsync(parent_fd)


def _read_regular_at(parent_fd: int, name: str, label: str) -> tuple[bytes, int]:
    descriptor = os.open(name, _file_flags(), dir_fd=parent_fd)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError(f"{label} must be a unique regular file")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(descriptor)
        if _file_identity(before) != _file_identity(after):
            raise ValueError(f"{label} changed while reading")
        return b"".join(chunks), stat.S_IMODE(before.st_mode)
    finally:
        os.close(descriptor)


def _read_optional_at(parent_fd: int, name: str, label: str) -> tuple[bytes, int] | None:
    try:
        return _read_regular_at(parent_fd, name, label)
    except FileNotFoundError:
        return None


def _recovery_name(state_name: str) -> str:
    return f".{state_name}.recovery"


def _recovery_bytes(
    state_name: str,
    phase: str,
    previous_payload: bytes,
    published_payload: bytes,
    mode: int,
) -> bytes:
    record = {
        "version": RECOVERY_VERSION,
        "state_name": state_name,
        "phase": phase,
        "mode": mode,
        "previous_sha256": hashlib.sha256(previous_payload).hexdigest(),
        "published_sha256": hashlib.sha256(published_payload).hexdigest(),
        "previous_payload": base64.b64encode(previous_payload).decode("ascii"),
        "published_payload": base64.b64encode(published_payload).decode("ascii"),
    }
    return (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _decode_recovery(
    data: bytes,
    state_name: str,
) -> tuple[str, bytes, bytes, int]:
    try:
        record = json.loads(data.decode("ascii"))
        phase = record["phase"]
        previous_payload = base64.b64decode(record["previous_payload"], validate=True)
        published_payload = base64.b64decode(record["published_payload"], validate=True)
        mode = record["mode"]
        if (
            record.get("version") != RECOVERY_VERSION
            or record.get("state_name") != state_name
            or phase not in {"prepared", "committed"}
            or type(mode) is not int
            or mode < 0
            or mode > 0o7777
            or record.get("previous_sha256") != hashlib.sha256(previous_payload).hexdigest()
            or record.get("published_sha256") != hashlib.sha256(published_payload).hexdigest()
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise StateRecoveryError("workflow state recovery marker is invalid") from exc
    return phase, previous_payload, published_payload, mode


def _read_recovery(
    parent_fd: int,
    state_name: str,
) -> tuple[str, bytes, bytes, int] | None:
    marker_name = _recovery_name(state_name)
    try:
        data, _mode = _read_regular_at(parent_fd, marker_name, "workflow state recovery marker")
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise StateRecoveryError("workflow state recovery marker is invalid") from exc
    return _decode_recovery(data, state_name)


def _replace_with_retry(
    parent_fd: int,
    source_name: str,
    destination_name: str,
    expected_payload: bytes,
    label: str,
) -> None:
    last_error: OSError | None = None
    for _attempt in range(2):
        try:
            os.replace(
                source_name,
                destination_name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
            )
            return
        except OSError as exc:
            last_error = exc
            current = _read_optional_at(parent_fd, destination_name, label)
            if current is not None and current[0] == expected_payload:
                return
    current = _read_optional_at(parent_fd, destination_name, label)
    if current is not None and current[0] == expected_payload:
        return
    raise StateRecoveryError(f"{label} could not be verified after replace") from last_error


def _write_recovery(
    parent_fd: int,
    state_name: str,
    phase: str,
    previous_payload: bytes,
    published_payload: bytes,
    mode: int,
    *,
    create: bool,
) -> None:
    marker_name = _recovery_name(state_name)
    payload = _recovery_bytes(state_name, phase, previous_payload, published_payload, mode)
    temporary_name = _write_temp(parent_fd, f".{marker_name}.", payload, 0o600)
    try:
        if create:
            try:
                os.link(
                    temporary_name,
                    marker_name,
                    src_dir_fd=parent_fd,
                    dst_dir_fd=parent_fd,
                    follow_symlinks=False,
                )
            except FileExistsError as exc:
                raise StateRecoveryError("workflow state recovery marker already exists") from exc
            _unlink_at(parent_fd, temporary_name)
            temporary_name = None
        else:
            _replace_with_retry(
                parent_fd,
                temporary_name,
                marker_name,
                payload,
                "workflow state recovery marker",
            )
        _sync_directory(parent_fd)
        marker = _read_recovery(parent_fd, state_name)
        if marker != (phase, previous_payload, published_payload, mode):
            raise StateRecoveryError("workflow state recovery marker could not be verified")
    finally:
        if temporary_name is not None:
            _unlink_at(parent_fd, temporary_name)


def _clear_recovery(
    parent_fd: int,
    state_name: str,
    expected_payloads: tuple[bytes, ...],
) -> None:
    current = _read_optional_at(parent_fd, state_name, "workflow state")
    if current is None or current[0] not in expected_payloads:
        raise StateRecoveryError("workflow state differs from its recoverable transaction states")
    if _read_recovery(parent_fd, state_name) is None:
        return
    _unlink_at(parent_fd, _recovery_name(state_name))
    _sync_directory(parent_fd)
    if _read_recovery(parent_fd, state_name) is not None:
        raise StateRecoveryError("workflow state recovery marker could not be removed")


def _restore_state_at(
    parent_fd: int,
    state_name: str,
    previous_payload: bytes,
    mode: int,
) -> None:
    temporary_name = _write_temp(parent_fd, f".{state_name}.rollback.", previous_payload, mode)
    try:
        _replace_with_retry(
            parent_fd,
            temporary_name,
            state_name,
            previous_payload,
            "workflow state rollback",
        )
        _sync_directory(parent_fd)
        current = _read_optional_at(parent_fd, state_name, "workflow state")
        if current is None or current[0] != previous_payload:
            raise StateRecoveryError("workflow state rollback could not be verified")
    finally:
        _unlink_at(parent_fd, temporary_name)


def _recover_state_at(parent_fd: int, state_name: str) -> None:
    recovery = _read_recovery(parent_fd, state_name)
    if recovery is None:
        return
    phase, previous_payload, published_payload, mode = recovery
    current = _read_optional_at(parent_fd, state_name, "workflow state")
    current_payload = current[0] if current is not None else None
    if phase == "committed":
        if current_payload != published_payload:
            raise StateRecoveryError("committed workflow state recovery marker does not match state")
        _clear_recovery(parent_fd, state_name, (published_payload,))
        return
    if current_payload not in {previous_payload, published_payload}:
        raise StateRecoveryError("workflow state differs from its recoverable transaction states")
    if current_payload == published_payload:
        _restore_state_at(parent_fd, state_name, previous_payload, mode)
    _clear_recovery(parent_fd, state_name, (previous_payload,))


def recover_state(state_path: Path) -> None:
    """Recover an unfinished state transaction before any caller interprets it."""
    parent_fd = _open_state_parent(state_path)
    try:
        fcntl.flock(parent_fd, fcntl.LOCK_EX)
        _recover_state_at(parent_fd, state_path.name)
    finally:
        os.close(parent_fd)


def read_recovered_state(state_path: Path) -> tuple[bytes, int]:
    """Recover and read state while the same directory lock is held."""
    parent_fd = _open_state_parent(state_path)
    try:
        fcntl.flock(parent_fd, fcntl.LOCK_EX)
        _recover_state_at(parent_fd, state_path.name)
        return _read_state_at(parent_fd, state_path.name)
    finally:
        os.close(parent_fd)


def with_recovered_state(
    state_path: Path,
    callback: Callable[[bytes, int], Any],
) -> Any:
    """Run one writer-side state callback while recovery and the directory lock are held."""
    parent_fd = _open_state_parent(state_path)
    try:
        fcntl.flock(parent_fd, fcntl.LOCK_EX)
        _recover_state_at(parent_fd, state_path.name)
        payload, mode = _read_state_at(parent_fd, state_path.name)
        return callback(payload, mode)
    finally:
        os.close(parent_fd)


def with_workflow_root_lock(
    workspace_root: Path,
    callback: Callable[[int], Any],
) -> Any:
    """Run a callback while holding the workflow writer lock for one case.

    State updates lock the directory containing ``workflow_state.json`` rather
    than a sidecar lock file.  Maintenance operations that rename the case
    directory must use this same lock, otherwise a running task can be added
    between their preflight check and the rename.  The callback receives the
    locked directory descriptor and must not close it.

    The state file itself need not exist.  This is useful for the manual
    restart helper, which also supports a legacy ``task_info.json``-only run.
    The directory is opened component by component with ``O_NOFOLLOW`` so a
    caller cannot replace the case root with a symlink while the lock is held.
    """
    root = Path(workspace_root)
    state_path = root / "workflow_state.json"
    parent_fd = _open_state_parent(state_path)
    try:
        fcntl.flock(parent_fd, fcntl.LOCK_EX)
        # The path may have been renamed while this descriptor waited for the
        # lock (for example, another manual restart may have completed).  Do
        # not let a stale descriptor operate on the old inode.
        _verify_parent_path(state_path, parent_fd)
        return callback(parent_fd)
    finally:
        os.close(parent_fd)


def read_state_readonly(state_path: Path) -> tuple[bytes, int]:
    """Read state without repairing it; only a verified committed marker is readable."""
    parent_fd = _open_state_parent(state_path)
    try:
        fcntl.flock(parent_fd, fcntl.LOCK_SH)
        recovery = _read_recovery(parent_fd, state_path.name)
        current = None
        if recovery is not None:
            phase, _previous_payload, published_payload, _mode = recovery
            current = _read_optional_at(parent_fd, state_path.name, "workflow state")
            if phase != "committed":
                raise StateRecoveryError("workflow state recovery is pending; read-only validation stopped")
            if current is None or current[0] != published_payload:
                raise StateRecoveryError("committed workflow state recovery marker does not match state")
        if current is not None:
            return current
        return _read_state_at(parent_fd, state_path.name)
    finally:
        os.close(parent_fd)


def _write_state(
    state_path: Path,
    state: dict[str, Any],
    *,
    before_replace: Callable[[], None] | None = None,
    after_replace: Callable[[], None] | None = None,
    _parent_fd: int | None = None,
    _state_name: str | None = None,
    _previous_payload: bytes | None = None,
    _mode: int | None = None,
) -> None:
    """Atomically replace state after its caller has completed all checks."""
    payload = (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode()
    state_name = _state_name or Path(state_path).name
    if _parent_fd is None:
        parent_fd = _open_state_parent(state_path)
        try:
            previous_payload, mode = _read_state_at(parent_fd, state_name)
            return _write_state(
                state_path,
                state,
                before_replace=before_replace,
                after_replace=after_replace,
                _parent_fd=parent_fd,
                _state_name=state_name,
                _previous_payload=previous_payload,
                _mode=mode,
            )
        finally:
            os.close(parent_fd)

    if _previous_payload is None or _mode is None:
        _previous_payload, _mode = _read_state_at(_parent_fd, state_name)
    _verify_parent_path(state_path, _parent_fd)
    journal_created = False
    temporary_name: str | None = None
    replaced = False
    committed_recorded = False

    def abort_before_publish() -> None:
        nonlocal journal_created
        if not journal_created:
            return
        current = _read_optional_at(_parent_fd, state_name, "workflow state")
        if current is None or current[0] != _previous_payload:
            raise StateRecoveryError("workflow state publish failed with unrecognized state bytes")
        _clear_recovery(_parent_fd, state_name, (_previous_payload,))
        journal_created = False

    def rollback_after_publish() -> None:
        nonlocal journal_created
        recovery = _read_recovery(_parent_fd, state_name)
        if recovery is None:
            raise StateRecoveryError("workflow state rollback has no recovery marker")
        phase, previous_payload, _published_payload, mode = recovery
        if phase != "prepared" or previous_payload != _previous_payload or mode != _mode:
            raise StateRecoveryError("workflow state rollback marker is not prepared for this update")
        current = _read_optional_at(_parent_fd, state_name, "workflow state")
        if current is None or current[0] not in {previous_payload, _published_payload}:
            raise StateRecoveryError("workflow state differs from its recoverable transaction states")
        _restore_state_at(_parent_fd, state_name, _previous_payload, _mode)
        _clear_recovery(_parent_fd, state_name, (_previous_payload,))
        journal_created = False

    def accept_committed() -> None:
        nonlocal journal_created
        recovery = _read_recovery(_parent_fd, state_name)
        current = _read_optional_at(_parent_fd, state_name, "workflow state")
        if current is None or current[0] != payload:
            raise StateRecoveryError("committed workflow state does not match published bytes")
        if recovery is None:
            journal_created = False
            return
        phase, _previous_payload, published_payload, _mode = recovery
        if phase != "committed" or published_payload != payload:
            raise StateRecoveryError("committed workflow state recovery marker is invalid")
        try:
            _clear_recovery(_parent_fd, state_name, (payload,))
        except Exception as cleanup_error:
            current = _read_optional_at(_parent_fd, state_name, "workflow state")
            if current is None or current[0] != payload:
                raise StateRecoveryError("committed workflow state could not be verified") from cleanup_error
            recovery = _read_recovery(_parent_fd, state_name)
            if recovery is None:
                journal_created = False
                return
            phase, _previous_payload, published_payload, _mode = recovery
            if phase != "committed" or published_payload != payload:
                raise StateRecoveryError("committed workflow state recovery marker is invalid") from cleanup_error
            warnings.warn(
                "workflow state committed; recovery marker cleanup remains pending: "
                f"{cleanup_error}",
                RuntimeWarning,
                stacklevel=2,
            )
        else:
            journal_created = False

    try:
        _write_recovery(
            _parent_fd,
            state_name,
            "prepared",
            _previous_payload,
            payload,
            _mode,
            create=True,
        )
        journal_created = True
        temporary_name = _write_temp(_parent_fd, f".{state_name}.", payload, _mode)
        try:
            _verify_parent_path(state_path, _parent_fd)
            if before_replace is not None:
                before_replace()
            _verify_parent_path(state_path, _parent_fd)
            try:
                os.replace(
                    temporary_name,
                    state_name,
                    src_dir_fd=_parent_fd,
                    dst_dir_fd=_parent_fd,
                )
                replaced = True
            except OSError as exc:
                current = _read_optional_at(_parent_fd, state_name, "workflow state")
                if current is not None and current[0] == payload:
                    replaced = True
                elif current is not None and current[0] == _previous_payload:
                    abort_before_publish()
                    raise exc
                else:
                    raise StateRecoveryError("workflow state publish failed with unrecognized state bytes") from exc
        except Exception:
            if not replaced:
                abort_before_publish()
                raise
            try:
                rollback_after_publish()
            except Exception as recovery_error:
                raise StateRecoveryError("workflow state rollback failed; recovery marker retained") from recovery_error
            raise

        try:
            _sync_directory(_parent_fd)
            _verify_parent_path(state_path, _parent_fd)
            if after_replace is not None:
                after_replace()
            _verify_parent_path(state_path, _parent_fd)
            _write_recovery(
                _parent_fd,
                state_name,
                "committed",
                _previous_payload,
                payload,
                _mode,
                create=False,
            )
            committed_recorded = True
            _clear_recovery(_parent_fd, state_name, (payload,))
            journal_created = False
        except Exception:
            recovery = _read_recovery(_parent_fd, state_name)
            if committed_recorded or (recovery is not None and recovery[0] == "committed"):
                accept_committed()
                return
            try:
                rollback_after_publish()
            except Exception as recovery_error:
                raise StateRecoveryError("workflow state rollback failed; recovery marker retained") from recovery_error
            raise
    finally:
        if temporary_name is not None and not replaced:
            _unlink_at(_parent_fd, temporary_name)


def _update_state(
    state_path: Path,
    expected_revision: int,
    build_operations: Callable[[dict[str, Any]], object],
    *,
    protect_reply_selection: bool = False,
    before_replace: Callable[[], None] | None = None,
    after_replace: Callable[[], None] | None = None,
    _allow_runtime_terminalization: tuple[str, str, str, int, str] | None = None,
    _allow_unbound_prelaunch_interrupt: tuple[str, str, str] | None = None,
    _allow_prelaunch_supersession: tuple[str, str, str] | None = None,
    _allow_interrupted_resume: tuple[str, str, str, int] | None = None,
    _allow_interrupted_report_failure: tuple[str, str, str, int, str] | None = None,
    _allow_v7_accept: tuple[str, str] | None = None,
    _allow_v7_local_terminalization: tuple[str, str, str] | None = None,
    _allow_v7_prelaunch_terminalization: tuple[str, str, str] | None = None,
) -> int:
    parent_fd = _open_state_parent(state_path)
    created_root_snapshots: list[Path] = []
    previous_payload: bytes | None = None
    next_payload: bytes | None = None
    try:
        fcntl.flock(parent_fd, fcntl.LOCK_EX)
        _recover_state_at(parent_fd, state_path.name)
        previous_payload, mode = _read_state_at(parent_fd, state_path.name)
        original = json.loads(previous_payload.decode("utf-8"))
        if not isinstance(original, dict):
            raise ValueError("workflow state must be an object")
        revision = original.get("revision")
        if type(revision) is not int or revision != expected_revision:
            raise ValueError(f"expected revision {expected_revision}, found {revision!r}")

        # The callback receives a throwaway snapshot.  It can revalidate the
        # current state while the lock is held, but only returned JSON Patch
        # operations are allowed to reach the persisted state.
        snapshot = json.loads(json.dumps(original))
        operations = build_operations(snapshot)
        if operations is _NO_STATE_CHANGE:
            return revision
        if protect_reply_selection:
            reject_cli_reply_selection_operations(operations, original)
        revalidated_attempts = validate_revalidated_search_attempt_operations(
            state_path, original, operations
        )
        reject_immutable_attempt_status_operations(
            operations,
            original,
            revalidated_attempts=revalidated_attempts,
            resumed_attempt=_allow_interrupted_resume,
            interrupted_report_failure=_allow_interrupted_report_failure,
            prelaunch_supersession=_allow_prelaunch_supersession,
        )
        validate_user_accepted_attempt_copy_operations(state_path, original, operations)
        if isinstance(operations, list):
            operations = [
                *operations,
                *_root_selection_snapshot_operations(
                    state_path,
                    original,
                    operations,
                    created=created_root_snapshots,
                ),
            ]
        previous_state = json.loads(json.dumps(original))
        apply_operations(original, operations)
        legacy_version_operations = WORKFLOW_V7.legacy_extension_version_operations(previous_state, original)
        if legacy_version_operations:
            apply_operations(original, legacy_version_operations)
        _validate_fetch_selection_projection(state_path, previous_state, original)
        _validate_pending_gap_route_projection(original)
        _validate_prelaunch_failure_transition(
            previous_state, original, _allow_v7_prelaunch_terminalization,
        )
        validate_runtime_binding_transition(
            previous_state,
            original,
            _allow_runtime_terminalization=_allow_runtime_terminalization,
            _allow_unbound_prelaunch_interrupt=_allow_unbound_prelaunch_interrupt,
            _allow_v7_local_terminalization=_allow_v7_local_terminalization,
            _allow_interrupted_resume=_allow_interrupted_resume,
        )
        WORKFLOW_V7.validate_transition(previous_state, original, accepted=_allow_v7_accept)
        original["revision"] = revision + 1
        next_payload = (json.dumps(original, ensure_ascii=False, indent=2) + "\n").encode()
        _write_state(
            state_path,
            original,
            before_replace=before_replace,
            after_replace=after_replace,
            _parent_fd=parent_fd,
            _state_name=state_path.name,
            _previous_payload=previous_payload,
            _mode=mode,
        )
        return original["revision"]
    except Exception as exc:
        if created_root_snapshots:
            current_payload: bytes | None = None
            try:
                current_payload, _ = _read_state_at(parent_fd, state_path.name)
            except OSError:
                pass
            if current_payload in {None, previous_payload} and current_payload != next_payload:
                cleanup_errors: list[str] = []
                for snapshot in reversed(created_root_snapshots):
                    try:
                        REPLY_SECURITY.unlink_path(snapshot, "root selected result snapshot")
                    except (OSError, REPLY_SECURITY.SecurityError) as cleanup_error:
                        cleanup_errors.append(str(cleanup_error))
                if cleanup_errors:
                    raise StateRecoveryError(
                        "root selection snapshot cleanup failed: " + "; ".join(cleanup_errors)
                    ) from exc
        raise
    finally:
        os.close(parent_fd)


def validate_revalidated_search_attempt_operations(
    state_path: Path, state: dict[str, Any], operations: object
) -> set[tuple[str, str]]:
    """Allow an unchanged Search result rejected only by a fixed validator."""
    if not isinstance(operations, list):
        return set()
    projected = json.loads(json.dumps(state))
    apply_operations(projected, operations)
    original_tasks = state.get("tasks")
    projected_tasks = projected.get("tasks")
    allowed: set[tuple[str, str]] = set()
    for task_key, original_task in original_tasks.items() if isinstance(original_tasks, dict) else []:
        projected_task = projected_tasks.get(task_key) if isinstance(projected_tasks, dict) else None
        if not isinstance(original_task, dict) or original_task.get("agent") != "search" or not isinstance(projected_task, dict):
            continue
        original_attempts = original_task.get("attempts")
        projected_attempts = projected_task.get("attempts")
        for original_attempt in original_attempts if isinstance(original_attempts, list) else []:
            if not isinstance(original_attempt, dict) or original_attempt.get("status") != "failed":
                continue
            attempt_id = original_attempt.get("attempt_id")
            matches = [
                attempt for attempt in projected_attempts or []
                if isinstance(attempt, dict) and attempt.get("attempt_id") == attempt_id
            ] if isinstance(projected_attempts, list) else []
            if len(matches) != 1 or matches[0].get("status") != "completed":
                continue
            attempt = matches[0]
            override = attempt.get("user_authorized_override")
            scope = override.get("scope") if isinstance(override, dict) else None
            if (
                not isinstance(override, dict)
                or override.get("authorized_by") != "user"
                or not isinstance(scope, list)
                or set(scope) != VALIDATOR_REVALIDATION_SCOPE
                or len(scope) != 1
                or not isinstance(override.get("reason"), str)
                or not override["reason"].strip()
                or override.get("executor") != "coordinator"
            ):
                continue
            if (
                not isinstance(attempt_id, str)
                or projected_task.get("status") != "completed"
                or projected_task.get("selected_attempt") != attempt_id
                or not str(original_attempt.get("reason", "")).startswith("workflow_contract_validation_failed_")
            ):
                raise ValueError("validator revalidation requires one failed Search attempt selected atomically")
            expected_attempt = json.loads(json.dumps(original_attempt))
            expected_attempt.update(status="completed", user_authorized_override=override)
            if attempt != expected_attempt:
                raise ValueError("validator revalidation may change only status and authorization metadata")
            try:
                output = REPLY_SECURITY.read_relative(
                    state_path.parent, attempt.get("output_file"), "validator-revalidated Search result"
                )
                payload = REPLY_SECURITY.parse_json(output, "validator-revalidated Search result")
                REPLY_SECURITY.validate_root_selected_attempt(
                    state_path.parent, task_key, attempt_id, attempt.get("attempt_dir"),
                    attempt.get("output_file"), payload=payload,
                    label="validator-revalidated Search result",
                )
                for artifact in attempt.get("artifact_files", []):
                    REPLY_SECURITY.read_relative(
                        state_path.parent, artifact, "validator-revalidated Search artifact"
                    )
            except REPLY_SECURITY.SecurityError as exc:
                raise ValueError("validator-revalidated Search evidence is unsafe") from exc
            if output.digest != attempt.get("result_sha256"):
                raise ValueError("validator-revalidated Search result SHA-256 mismatch")
            validator_spec = importlib.util.spec_from_file_location(
                "workflow_state_search_validator", ROOT / "scripts" / "validate_workflow_contract.py"
            )
            assert validator_spec and validator_spec.loader
            validator = importlib.util.module_from_spec(validator_spec)
            validator_spec.loader.exec_module(validator)
            errors: list[str] = []
            if payload.get("retrieval_contract_version") != 2:
                errors.append("validator revalidation currently supports Search v2 only")
            elif payload.get("search_goal") in {"novelty_search", "common_knowledge_evidence"} and "patsnap" in json.dumps(payload, ensure_ascii=False).casefold():
                errors.append("novelty/common Search v2 must remain EPO-only")
            else:
                validator.validate_search_result(output.path, payload, errors)
            if errors:
                raise ValueError(f"validator-revalidated Search result is still invalid: {errors[0]}")
            allowed.add((task_key, attempt_id))
    return allowed


def reject_immutable_attempt_status_operations(
    operations: object, state: dict[str, Any] | None = None,
    *, revalidated_attempts: set[tuple[str, str]] = frozenset(),
    resumed_attempt: tuple[str, str, str, int] | None = None,
    interrupted_report_failure: tuple[str, str, str, int, str] | None = None,
    prelaunch_supersession: tuple[str, str, str] | None = None,
) -> None:
    """Keep generic patches from reviving historical attempts."""
    if not isinstance(operations, list) or not isinstance(state, dict):
        return
    original_tasks = state.get("tasks")
    if not isinstance(original_tasks, dict):
        return
    projected = json.loads(json.dumps(state))
    apply_operations(projected, operations)
    projected_tasks = projected.get("tasks")
    for task_key, original_task in original_tasks.items():
        if not isinstance(original_task, dict) or not isinstance(original_task.get("attempts"), list):
            continue
        projected_task = projected_tasks.get(task_key) if isinstance(projected_tasks, dict) else None
        projected_attempts = projected_task.get("attempts") if isinstance(projected_task, dict) else None
        for original_attempt in original_task["attempts"]:
            if not isinstance(original_attempt, dict):
                continue
            status = original_attempt.get("status")
            if status not in {"failed", "interrupted"}:
                continue
            attempt_id = original_attempt.get("attempt_id")
            matches = [
                attempt for attempt in projected_attempts or []
                if isinstance(attempt, dict) and attempt.get("attempt_id") == attempt_id
            ] if isinstance(projected_attempts, list) else []
            if (
                status == "failed"
                and (task_key, attempt_id) in revalidated_attempts
                and len(matches) == 1
                and matches[0].get("status") == "completed"
            ):
                continue
            if (
                status == "interrupted"
                and resumed_attempt is not None
                and (task_key, attempt_id) == resumed_attempt[:2]
                and len(matches) == 1
                and matches[0].get("status") == "running"
            ):
                continue
            if (
                status == "interrupted"
                and interrupted_report_failure is not None
                and (task_key, attempt_id) == interrupted_report_failure[:2]
                and len(matches) == 1
                and matches[0].get("status") == "failed"
            ):
                continue
            if (
                status == "interrupted"
                and prelaunch_supersession is not None
                and (task_key, attempt_id) == prelaunch_supersession[:2]
                and len(matches) == 1
                and matches[0].get("status") == "superseded"
            ):
                continue
            allowed = {"failed"} if status == "failed" else {"interrupted", "late_completed"}
            if len(matches) == 1 and matches[0].get("status") in allowed:
                continue
            raise ValueError(
                "failed attempts are immutable; create a new attempt"
                if status == "failed"
                else "interrupted attempts may only remain interrupted or become late_completed"
            )


def _runtime_binding(record: object, label: str) -> tuple[str, int] | None:
    if not isinstance(record, dict):
        return None
    present = [field in record for field in RUNTIME_BINDING_FIELDS]
    if not any(present):
        return None
    if not all(present):
        raise ValueError(f"{label}: runtime_task_id and runtime_generation must be recorded together")
    runtime_task_id = record["runtime_task_id"]
    runtime_generation = record["runtime_generation"]
    if not isinstance(runtime_task_id, str) or not runtime_task_id.strip():
        raise ValueError(f"{label}: runtime_task_id must be a non-empty string")
    if type(runtime_generation) is not int or runtime_generation < 1:
        raise ValueError(f"{label}: runtime_generation must be a positive integer")
    return runtime_task_id, runtime_generation


def validate_runtime_binding_transition(
    original: dict[str, Any],
    projected: dict[str, Any],
    *,
    _allow_runtime_terminalization: tuple[str, str, str, int, str] | None = None,
    _allow_unbound_prelaunch_interrupt: tuple[str, str, str] | None = None,
    _allow_v7_local_terminalization: tuple[str, str, str] | None = None,
    _allow_interrupted_resume: tuple[str, str, str, int] | None = None,
) -> None:
    """Keep runtime and new comparative Fetch identities immutable."""

    def task_attempts(state: dict[str, Any]) -> dict[tuple[str, str], list[dict[str, Any]]]:
        found: dict[tuple[str, str], list[dict[str, Any]]] = {}
        tasks = state.get("tasks")
        if not isinstance(tasks, dict):
            return found
        for task_key, task in tasks.items():
            attempts = task.get("attempts") if isinstance(task, dict) else None
            if not isinstance(task_key, str) or not isinstance(attempts, list):
                continue
            for attempt in attempts:
                attempt_id = attempt.get("attempt_id") if isinstance(attempt, dict) else None
                if isinstance(attempt_id, str) and attempt_id:
                    found.setdefault((task_key, attempt_id), []).append(attempt)
        return found

    original_attempts = task_attempts(original)
    projected_attempts = task_attempts(projected)
    original_tasks = original.get("tasks")
    projected_tasks = projected.get("tasks")

    def marker_task_keys(state: dict[str, Any]) -> set[str]:
        running = state.get("running_tasks")
        tasks = state.get("tasks")
        if not isinstance(running, list) or not isinstance(tasks, dict):
            return set()
        return {
            marker["task_key"]
            for marker in running
            if isinstance(marker, dict)
            and isinstance(marker.get("task_key"), str)
            and isinstance(tasks.get(marker["task_key"]), dict)
            and isinstance(tasks[marker["task_key"]].get("attempts"), list)
        }

    def modern_attempt_task_keys(state: dict[str, Any]) -> set[str]:
        tasks = state.get("tasks")
        if not isinstance(tasks, dict):
            return set()
        return {
            task_key
            for task_key, task in tasks.items()
            if isinstance(task_key, str)
            and isinstance(task, dict)
            and isinstance(task.get("attempts"), list)
            and any(
                isinstance(attempt, dict)
                and attempt.get("status") == "running"
                and isinstance(attempt.get("attempt_id"), str)
                and bool(attempt["attempt_id"])
                and isinstance(attempt.get("attempt_dir"), str)
                and bool(attempt["attempt_dir"])
                and isinstance(attempt.get("output_file"), str)
                and bool(attempt["output_file"])
                and isinstance(attempt.get("input_files"), list)
                for attempt in task["attempts"]
            )
        }

    modern_task_keys = (
        marker_task_keys(original)
        | marker_task_keys(projected)
        | modern_attempt_task_keys(original)
        | modern_attempt_task_keys(projected)
    )

    for key, attempts in original_attempts.items():
        if len(attempts) != 1:
            if any("input_origin" in attempt for attempt in attempts):
                raise ValueError(f"task attempt {key!r}: input_origin is ambiguous")
            continue
        projected_matches = projected_attempts.get(key, [])
        if len(projected_matches) != 1:
            if "reply_fetch_context" in attempts[0]:
                raise ValueError(f"task attempt {key!r}: Reply Fetch registration is immutable")
            if "input_origin" in attempts[0]:
                raise ValueError(f"task attempt {key!r}: input_origin is immutable")
            continue
        before, after = attempts[0], projected_matches[0]
        if "reply_fetch_context" in before or "reply_fetch_context" in after:
            for field in ("reply_fetch_context", "reply_round_id", "input_files", "attempt_dir", "output_file", "fulltext_output_file", "mode", "contract_version"):
                if before.get(field) != after.get(field) or (field in before) != (field in after):
                    raise ValueError(f"task attempt {key!r}: Reply Fetch {field} is immutable")
            task_before = original_tasks.get(key[0]) if isinstance(original_tasks, dict) else None
            task_after = projected_tasks.get(key[0]) if isinstance(projected_tasks, dict) else None
            if not isinstance(task_before, dict) or not isinstance(task_after, dict) or any(task_before.get(field) != task_after.get(field) for field in ("agent", "mode", "reply_round_id")):
                raise ValueError(f"task attempt {key!r}: Reply Fetch task identity is immutable")
            old_markers = [item for item in original.get("running_tasks", []) if isinstance(item, dict) and (item.get("task_key"), item.get("attempt_id")) == key]
            new_markers = [item for item in projected.get("running_tasks", []) if isinstance(item, dict) and (item.get("task_key"), item.get("attempt_id")) == key]
            if len(old_markers) == len(new_markers) == 1 and old_markers[0].get("input_files") != new_markers[0].get("input_files"):
                raise ValueError(f"task attempt {key!r}: Reply Fetch running input_files is immutable")
        for field in HISTORY_DISPATCH_FIELDS:
            if field in before and after.get(field) != before.get(field):
                raise ValueError(f"task attempt {key!r}: {field} is immutable")
        if ("input_origin" in before) != ("input_origin" in after):
            raise ValueError(f"task attempt {key!r}: input_origin is immutable")
        if "input_origin" not in before:
            continue
        if (
            before.get("input_origin") not in FETCH_INPUT_ORIGINS
            or after.get("input_origin") != before.get("input_origin")
        ):
            raise ValueError(f"task attempt {key!r}: input_origin is invalid or immutable")

    for key, attempts in projected_attempts.items():
        task_key, _attempt_id = key
        if any(
            "input_origin" in attempt
            and attempt.get("input_origin") not in FETCH_INPUT_ORIGINS
            for attempt in attempts
        ):
            raise ValueError(f"task attempt {key!r}: input_origin is invalid")
        task = projected_tasks.get(task_key) if isinstance(projected_tasks, dict) else None
        original_task = original_tasks.get(task_key) if isinstance(original_tasks, dict) else None
        already_comparative = (
            isinstance(original_task, dict)
            and original_task.get("agent") == "fetch"
            and COMPARATIVE_FETCH_TASK_RE.fullmatch(task_key) is not None
            and key in original_attempts
        )
        if (
            not isinstance(task, dict)
            or task.get("agent") != "fetch"
            or COMPARATIVE_FETCH_TASK_RE.fullmatch(task_key) is None
            or (len(attempts) == 1 and attempts[0].get("contract_version") == 7
                and attempts[0].get("mode") in {"candidate_document", "material_normalization"})
            or already_comparative
        ):
            continue
        if (
            len(attempts) != 1
            or attempts[0].get("input_origin") not in FETCH_INPUT_ORIGINS
        ):
            raise ValueError(
                f"new comparative Fetch attempt {key!r} requires a valid input_origin"
            )

    original_bindings: dict[tuple[str, str], tuple[str, int]] = {}
    projected_bindings: dict[tuple[str, str], tuple[str, int]] = {}
    runtime_records: dict[str, list[tuple[int, tuple[str, str], dict[str, Any], str, str | None]]] = {}

    for key, attempts in original_attempts.items():
        bindings = [
            binding
            for index, attempt in enumerate(attempts)
            if (binding := _runtime_binding(attempt, f"task attempt {key!r} #{index + 1}")) is not None
        ]
        if bindings:
            if len(attempts) != 1 or len(bindings) != 1:
                raise ValueError(f"task attempt {key!r}: runtime binding identity is ambiguous")
            original_bindings[key] = bindings[0]

    for key, attempts in projected_attempts.items():
        bindings = [
            binding
            for index, attempt in enumerate(attempts)
            if (binding := _runtime_binding(attempt, f"task attempt {key!r} #{index + 1}")) is not None
        ]
        if not bindings:
            continue
        if len(attempts) != 1 or len(bindings) != 1:
            raise ValueError(f"task attempt {key!r}: runtime binding identity is ambiguous")
        binding = bindings[0]
        task = projected_tasks.get(key[0]) if isinstance(projected_tasks, dict) else None
        agent = task.get("agent") if isinstance(task, dict) else None
        if not isinstance(agent, str) or not agent:
            raise ValueError(f"task attempt {key!r}: runtime binding requires a task agent")
        executor = attempts[0].get("executor")
        mode = executor.get("mode") if isinstance(executor, dict) and attempts[0].get("contract_version") == 7 else None
        runtime_records.setdefault(binding[0], []).append((binding[1], key, attempts[0], agent, mode))
        projected_bindings[key] = binding

    for runtime_task_id, records in runtime_records.items():
        agents = {record[3] for record in records}
        modes = {record[4] for record in records}
        generations = sorted(record[0] for record in records)
        if len(agents) != 1 and modes != {"coordinator"}:
            raise ValueError(
                f"runtime_task_id {runtime_task_id!r} may only be resumed by the same agent"
            )
        if (len(records) > 1 and modes != {"coordinator"}
                and len({record[1] for record in records}) > 1
                and any(record[1] not in original_bindings for record in records)):
            raise ValueError(f"runtime_task_id {runtime_task_id!r} cannot be reused by a specialist")
        if generations != list(range(1, len(records) + 1)):
            raise ValueError(
                f"runtime_task_id {runtime_task_id!r} generations must be unique and contiguous from 1"
            )
        newest = generations[-1]
        for generation, key, attempt, _agent, _mode in records:
            status = attempt.get("status")
            if status not in TERMINAL_ATTEMPT_STATUSES | {"running"}:
                raise ValueError(f"task attempt {key!r}: bound runtime status is invalid")
            if generation != newest and status not in TERMINAL_ATTEMPT_STATUSES:
                raise ValueError(
                    f"runtime_task_id {runtime_task_id!r} previous generation must be terminal before resume"
                )

    for key, binding in original_bindings.items():
        if projected_bindings.get(key) != binding:
            raise ValueError(
                f"task attempt {key!r}: runtime binding is immutable; create a new attempt"
            )

    original_runtime_task_ids = {binding[0] for binding in original_bindings.values()}
    new_bindings_by_runtime_id: dict[str, list[tuple[str, str]]] = {}
    for key, binding in projected_bindings.items():
        if key in original_bindings:
            continue
        attempt = projected_attempts[key][0]
        executor = attempt.get("executor")
        mode = executor.get("mode") if isinstance(executor, dict) and attempt.get("contract_version") == 7 else None
        prior_generations = [value[1] for old_key, value in original_bindings.items() if value[0] == binding[0] and old_key != key]
        expected_generation = max(prior_generations, default=0) + 1 if mode == "coordinator" else 1
        if binding[1] != expected_generation:
            raise ValueError(
                f"task attempt {key!r}: new runtime binding must use runtime_generation {expected_generation}"
            )
        new_bindings_by_runtime_id.setdefault(binding[0], []).append(key)
    for runtime_task_id, keys in new_bindings_by_runtime_id.items():
        if len(keys) > 1:
            raise ValueError(
                f"runtime_task_id {runtime_task_id!r} cannot be bound to a second attempt; "
                "use a new runtime task/session"
            )
        new_attempt = projected_attempts[keys[0]][0]
        executor = new_attempt.get("executor")
        coordinator_reuse = (
            isinstance(executor, dict)
            and new_attempt.get("contract_version") == 7
            and executor.get("mode") == "coordinator"
            and all(
                isinstance(projected_attempts[old_key][0].get("executor"), dict)
                and projected_attempts[old_key][0]["executor"].get("mode") == "coordinator"
                and projected_attempts[old_key][0].get("status") in TERMINAL_ATTEMPT_STATUSES
                and isinstance(projected_attempts[old_key][0].get("execution_ended"), dict)
                and projected_attempts[old_key][0]["execution_ended"].get("status") in {"completed", "cancelled", "stopped"}
                and projected_attempts[old_key][0]["execution_ended"].get("evidence")
                for old_key, value in original_bindings.items() if value[0] == runtime_task_id
            )
        )
        if runtime_task_id in original_runtime_task_ids and not coordinator_reuse:
            raise ValueError(
                f"runtime_task_id {runtime_task_id!r} cannot be bound to a second attempt; "
                "use a new runtime task/session"
            )

    original_running = original.get("running_tasks")
    for marker in original_running if isinstance(original_running, list) else []:
        task_key = marker.get("task_key") if isinstance(marker, dict) else None
        attempt_id = marker.get("attempt_id") if isinstance(marker, dict) else None
        if not isinstance(task_key, str) or not isinstance(attempt_id, str):
            continue
        key = (task_key, attempt_id)
        original_matches = original_attempts.get(key, [])
        projected_matches = projected_attempts.get(key, [])
        before = original_matches[0] if len(original_matches) == 1 else None
        after = projected_matches[0] if len(projected_matches) == 1 else None
        if not (
            isinstance(before, dict)
            and before.get("status") == "running"
            and isinstance(after, dict)
            and after.get("status") in {"failed", "interrupted"}
        ):
            continue
        binding = original_bindings.get(key)
        marker_binding = _runtime_binding(marker, f"running task {key!r}")
        if (
            _allow_v7_local_terminalization == (task_key, attempt_id, after["status"])
            and isinstance(before.get("executor"), dict)
            and before.get("contract_version") == 7
            and before["executor"].get("mode") == "coordinator"
            and marker_binding == binding
        ):
            continue
        if binding is None:
            allowed = (task_key, attempt_id, after["status"])
            if (
                marker_binding is not None
                or after["status"] != "interrupted"
                or _allow_unbound_prelaunch_interrupt != allowed
            ):
                raise ValueError(
                    f"task attempt {key!r}: modern running attempt must be bound and explicitly terminalized"
                )
            continue
        allowed = (task_key, attempt_id, binding[0], binding[1], after["status"])
        if marker_binding != binding or _allow_runtime_terminalization != allowed:
            raise ValueError(
                f"task attempt {key!r}: modern running attempt must be bound and explicitly terminalized"
            )

    projected_markers: dict[tuple[str, str], list[dict[str, Any]]] = {}
    running = projected.get("running_tasks")
    if isinstance(running, list):
        for index, marker in enumerate(running):
            binding = _runtime_binding(marker, f"running_tasks[{index}]")
            task_key = marker.get("task_key") if isinstance(marker, dict) else None
            attempt_id = marker.get("attempt_id") if isinstance(marker, dict) else None
            if not isinstance(task_key, str):
                if binding is not None:
                    raise ValueError(f"running_tasks[{index}]: runtime binding requires task_key and attempt_id")
                continue
            if not isinstance(attempt_id, str) or not attempt_id:
                raise ValueError(f"running_tasks[{index}]: modern marker requires attempt_id")
            key = (task_key, attempt_id)
            projected_markers.setdefault(key, []).append(marker)
            task = projected_tasks.get(task_key) if isinstance(projected_tasks, dict) else None
            attempts = projected_attempts.get(key, [])
            if (
                not isinstance(task, dict)
                or len(attempts) != 1
                or attempts[0].get("status") != "running"
                or task.get("status") != "running"
                or task.get("selected_attempt") is not None
                or marker.get("status") != "running"
                or marker.get("agent") != task.get("agent")
                or any(
                    marker.get(field) != attempts[0].get(field)
                    for field in ("attempt_dir", "output_file", "input_files")
                )
            ):
                raise ValueError(f"running task {key!r}: marker must exactly match one running attempt")
            attempt_binding = projected_bindings.get(key)
            if binding is None:
                if attempt_binding is not None:
                    raise ValueError(f"running task {key!r}: runtime binding is missing from its marker")
                continue
            if len(attempts) != 1 or binding != attempt_binding:
                raise ValueError(f"running task {key!r}: runtime binding does not match its attempt")

    for task_key in modern_task_keys:
        task = projected_tasks.get(task_key) if isinstance(projected_tasks, dict) else None
        attempts = task.get("attempts") if isinstance(task, dict) else None
        if not isinstance(attempts, list):
            raise ValueError(f"modern task {task_key!r}: attempts must be an array")
        running_attempts = [
            attempt for attempt in attempts
            if isinstance(attempt, dict) and attempt.get("status") == "running"
        ]
        task_markers = [
            marker for marker in (running if isinstance(running, list) else [])
            if isinstance(marker, dict) and marker.get("task_key") == task_key
        ]
        if running_attempts or task_markers:
            if task.get("status") != "running" or task.get("selected_attempt") is not None:
                raise ValueError(
                    f"modern task {task_key!r}: live attempt/marker requires an unselected running task"
                )
        if len(running_attempts) > 1:
            raise ValueError(f"modern task {task_key!r}: at most one attempt may be running")
        if len(running_attempts) == 1:
            attempt_id = running_attempts[0].get("attempt_id")
            key = (task_key, attempt_id)
            if (
                not isinstance(attempt_id, str)
                or not attempt_id
                or len(projected_attempts.get(key, [])) != 1
                or len(projected_markers.get(key, [])) != 1
            ):
                raise ValueError(
                    f"modern task {task_key!r}: running attempt requires one exact marker"
                )

    for key, binding in projected_bindings.items():
        attempts = projected_attempts.get(key, [])
        markers = projected_markers.get(key, [])
        if len(attempts) != 1:
            raise ValueError(f"task attempt {key!r}: runtime binding identity is ambiguous")
        if attempts[0].get("status") == "running":
            if (
                len(markers) != 1
                or _runtime_binding(markers[0], f"running task {key!r}") != binding
            ):
                raise ValueError(f"task attempt {key!r}: runtime binding requires one matching running marker")
        elif markers:
            raise ValueError(f"task attempt {key!r}: terminal runtime binding cannot have a running marker")

    for key, attempts in original_attempts.items():
        if not any(attempt.get("status") in TERMINAL_ATTEMPT_STATUSES for attempt in attempts):
            continue
        projected_matches = projected_attempts.get(key, [])
        resumed = (
            _allow_interrupted_resume is not None
            and key == _allow_interrupted_resume[:2]
            and len(attempts) == 1
            and attempts[0].get("status") == "interrupted"
            and len(projected_matches) == 1
            and projected_matches[0].get("status") == "running"
            and _runtime_binding(projected_matches[0], "resumed task attempt")
            == (_allow_interrupted_resume[2], _allow_interrupted_resume[3])
        )
        if (
            any(attempt.get("status") == "running" for attempt in projected_matches)
            and not resumed
        ) or (key in projected_markers and not resumed):
            raise ValueError(f"terminal task attempt {key!r} cannot be relaunched; create a new attempt")


def user_accepted_attempt_copy_requested(attempt: object) -> bool:
    if not isinstance(attempt, dict):
        return False
    override = attempt.get("user_authorized_override")
    scope = override.get("scope") if isinstance(override, dict) else None
    return (
        "copied_from_attempt_id" in attempt
        or "copied_from_result_sha256" in attempt
        or isinstance(scope, list)
        and any(item in {"attempt_copy", "manual_accept"} for item in scope if isinstance(item, str))
    )


def validate_user_accepted_attempt_copy(
    root: Path,
    task_key: str,
    attempt: dict[str, Any],
    prior_attempts: list[object],
) -> None:
    """Audit an identity-only copy accepted directly by the user."""
    override = attempt.get("user_authorized_override")
    scope = override.get("scope") if isinstance(override, dict) else None
    if (
        not isinstance(override, dict)
        or override.get("authorized_by") != "user"
        or not isinstance(scope, list)
        or not all(isinstance(item, str) and item for item in scope)
        or len(scope) != len(set(scope))
        or not MANUAL_ACCEPT_COPY_SCOPES.issubset(set(scope))
        or not isinstance(override.get("reason"), str)
        or not override["reason"].strip()
        or not isinstance(override.get("executor"), str)
        or not override["executor"].strip()
    ):
        raise ValueError("manual attempt copy requires explicit user retry_limit/attempt_copy/manual_accept authorization")
    attempt_id = attempt.get("attempt_id")
    match = ATTEMPT_ID_RE.fullmatch(attempt_id) if isinstance(attempt_id, str) else None
    source_id = attempt.get("copied_from_attempt_id")
    source_matches = [
        item for item in prior_attempts
        if isinstance(item, dict) and item.get("attempt_id") == source_id
    ]
    prior_numbers = [
        int(found.group(1))
        for item in prior_attempts
        if isinstance(item, dict)
        and isinstance(item.get("attempt_id"), str)
        and (found := ATTEMPT_ID_RE.fullmatch(item["attempt_id"]))
    ]
    if match is None or not prior_numbers or int(match.group(1)) != max(prior_numbers) + 1:
        raise ValueError("manual attempt copy must use the next sequential attempt_id")
    if len(source_matches) != 1 or source_id == attempt_id:
        raise ValueError("manual attempt copy source must be one prior attempt")
    source = source_matches[0]
    if source.get("status") not in {"failed", "interrupted", "completed", "late_completed", "superseded"}:
        raise ValueError("manual attempt copy source must be terminal")
    if attempt.get("status") not in {"completed", "superseded"}:
        raise ValueError("manual attempt copy must be completed or superseded")
    if source.get("artifact_files", []) != [] or attempt.get("artifact_files", []) != []:
        raise ValueError("manual attempt copy supports artifact-free results only")
    if attempt.get("input_files", []) != source.get("input_files", []):
        raise ValueError("manual attempt copy must preserve input_files")

    source_hash = source.get("result_sha256")
    copied_from_hash = attempt.get("copied_from_result_sha256")
    result_hash = attempt.get("result_sha256")
    if not all(isinstance(value, str) and SHA256_RE.fullmatch(value) for value in (source_hash, copied_from_hash, result_hash)):
        raise ValueError("manual attempt copy requires source and result SHA-256 bindings")
    if copied_from_hash != source_hash:
        raise ValueError("manual attempt copy source SHA-256 mismatch")
    try:
        source_dir, source_output = REPLY_SECURITY.validate_root_selected_attempt(
            root, task_key, source_id, source.get("attempt_dir"), source.get("output_file"),
            label=f"manual attempt copy source {task_key}",
        )
        copy_dir, copy_output = REPLY_SECURITY.validate_root_selected_attempt(
            root, task_key, attempt_id, attempt.get("attempt_dir"), attempt.get("output_file"),
            label=f"manual attempt copy {task_key}",
        )
        if copy_dir != source_dir.parent / attempt_id or copy_output.relative_to(copy_dir) != source_output.relative_to(source_dir):
            raise ValueError("manual attempt copy must preserve the source-relative output path")
        source_snapshot = REPLY_SECURITY.read_relative(root, source["output_file"], f"manual attempt copy source {task_key}")
        copy_snapshot = REPLY_SECURITY.read_relative(root, attempt["output_file"], f"manual attempt copy {task_key}")
        source_payload = REPLY_SECURITY.parse_json(source_snapshot, f"manual attempt copy source {task_key}")
        copy_payload = REPLY_SECURITY.parse_json(copy_snapshot, f"manual attempt copy {task_key}")
        REPLY_SECURITY.validate_root_selected_attempt(
            root, task_key, source_id, source["attempt_dir"], source["output_file"],
            payload=source_payload, label=f"manual attempt copy source {task_key}",
        )
        REPLY_SECURITY.validate_root_selected_attempt(
            root, task_key, attempt_id, attempt["attempt_dir"], attempt["output_file"],
            payload=copy_payload, label=f"manual attempt copy {task_key}",
        )
    except REPLY_SECURITY.SecurityError as exc:
        raise ValueError("manual attempt copy identity/path is invalid") from exc
    if source_snapshot.digest != source_hash or copy_snapshot.digest != result_hash:
        raise ValueError("manual attempt copy file SHA-256 mismatch")
    expected = json.loads(json.dumps(source_payload))
    expected["attempt_id"] = attempt_id
    if copy_payload != expected:
        raise ValueError("manual attempt copy may change only the top-level attempt_id")


def validate_user_accepted_attempt_copy_operations(
    state_path: Path, state: dict[str, Any], operations: object
) -> None:
    if not isinstance(operations, list):
        return
    projected = json.loads(json.dumps(state))
    apply_operations(projected, operations)
    original_tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    projected_tasks = projected.get("tasks") if isinstance(projected.get("tasks"), dict) else {}
    for task_key, task in projected_tasks.items():
        if not isinstance(task_key, str) or not isinstance(task, dict):
            continue
        attempts = task.get("attempts")
        if not isinstance(attempts, list):
            continue
        original_task = original_tasks.get(task_key)
        original_attempts = original_task.get("attempts") if isinstance(original_task, dict) else []
        original_by_id = {
            item.get("attempt_id"): item
            for item in original_attempts
            if isinstance(item, dict) and isinstance(item.get("attempt_id"), str)
        } if isinstance(original_attempts, list) else {}
        for index, attempt in enumerate(attempts):
            if not user_accepted_attempt_copy_requested(attempt):
                continue
            attempt_id = attempt.get("attempt_id")
            original_attempt = original_by_id.get(attempt_id)
            if original_attempt is not None and not user_accepted_attempt_copy_requested(original_attempt):
                raise ValueError("manual acceptance must create a new copied attempt")
            validate_user_accepted_attempt_copy(state_path.parent, task_key, attempt, attempts[:index])
            if original_attempt is None:
                if (
                    index != len(attempts) - 1
                    or task.get("selected_attempt") != attempt_id
                    or task.get("status") != "completed"
                    or attempt.get("status") != "completed"
                ):
                    raise ValueError("new manual attempt copy must be latest, completed, and selected atomically")
            elif isinstance(original_task, dict) and original_task.get("selected_attempt") != task.get("selected_attempt") == attempt_id:
                raise ValueError("manual rollback must create a new copied attempt")


def update_state(
    state_path: Path,
    expected_revision: int,
    operations: object,
    *,
    protect_reply_selection: bool = False,
) -> int:
    """Apply a caller-supplied restricted patch transaction."""
    return _update_state(
        state_path, expected_revision, lambda _snapshot: operations,
        protect_reply_selection=protect_reply_selection,
    )


def update_state_checked(
    state_path: Path,
    expected_revision: int,
    build_operations: Callable[[dict[str, Any]], object],
    *,
    before_replace: Callable[[], None] | None = None,
    after_replace: Callable[[], None] | None = None,
    _allow_unbound_prelaunch_interrupt: tuple[str, str, str] | None = None,
) -> int:
    """Revalidate the locked current state, then apply one restricted patch.

    This is intentionally a Python-only API.  Callers such as a candidate
    selector can make their validation and state transition inseparable while
    the normal CLI remains limited to explicit JSON Patch operations.
    """
    return _update_state(
        state_path,
        expected_revision,
        build_operations,
        before_replace=before_replace,
        after_replace=after_replace,
        _allow_unbound_prelaunch_interrupt=_allow_unbound_prelaunch_interrupt,
    )


def supersede_prelaunch_attempt(
    state_path: Path,
    expected_revision: int,
    task_key: str,
    attempt_id: str,
    superseded_by_attempt: str,
    superseded_reason: str,
    authorization_reason: str,
) -> int:
    """Retire one pre-launch attempt after a later attempt was selected.

    This narrow transaction is for a registered attempt that never acquired a
    native runtime and never produced a result.  It cannot be used to discard
    a running attempt, an attempt with evidence, or an unselected task.
    """
    values = (
        task_key,
        attempt_id,
        superseded_by_attempt,
        superseded_reason,
        authorization_reason,
    )
    if not all(isinstance(value, str) and value.strip() for value in values):
        raise ValueError("pre-launch supersession arguments must be non-empty strings")
    if attempt_id == superseded_by_attempt:
        raise ValueError("pre-launch supersession requires a different selected attempt")
    old_match = ATTEMPT_ID_RE.fullmatch(attempt_id)
    new_match = ATTEMPT_ID_RE.fullmatch(superseded_by_attempt)
    if old_match is None or new_match is None or int(new_match.group(1)) <= int(old_match.group(1)):
        raise ValueError("pre-launch supersession requires a later attempt_id")

    authorization = (task_key, attempt_id, superseded_by_attempt)
    supersession_authorization = {
        "authorized_by": "user",
        "scope": sorted(PRELAUNCH_SUPERSESSION_SCOPES),
        "reason": authorization_reason.strip(),
        "executor": "coordinator",
    }

    def build_operations(state: dict[str, Any]) -> object:
        tasks = state.get("tasks")
        running = state.get("running_tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) else None
        if not isinstance(task, dict) or not isinstance(running, list):
            raise ValueError("pre-launch supersession requires tasks/running_tasks")
        if task.get("status") != "completed" or task.get("selected_attempt") != superseded_by_attempt:
            raise ValueError("pre-launch supersession requires a completed task selected by the later attempt")

        attempts = task.get("attempts")
        matches = [
            (index, item)
            for index, item in enumerate(attempts if isinstance(attempts, list) else [])
            if isinstance(item, dict) and item.get("attempt_id") == attempt_id
        ]
        selected_matches = [
            item
            for item in attempts if isinstance(item, dict) and item.get("attempt_id") == superseded_by_attempt
        ] if isinstance(attempts, list) else []
        marker_matches = [
            item
            for item in running
            if isinstance(item, dict)
            and item.get("task_key") == task_key
            and item.get("attempt_id") == attempt_id
        ]
        if len(matches) != 1 or len(selected_matches) != 1 or marker_matches:
            raise ValueError("pre-launch supersession requires one exact unmarked attempt and selected successor")
        attempt_index, attempt = matches[0]
        successor = selected_matches[0]
        if attempt.get("status") != "interrupted":
            raise ValueError("pre-launch supersession requires an interrupted pre-launch attempt")
        if successor.get("status") not in {"completed", "late_completed"}:
            raise ValueError("pre-launch supersession successor must be completed")
        if attempt.get("error_code") != "CONTRACT_CORRECTION_NOT_STARTED":
            raise ValueError("pre-launch supersession requires CONTRACT_CORRECTION_NOT_STARTED")
        if "result_sha256" in attempt:
            raise ValueError("pre-launch supersession cannot discard a hashed result")
        if attempt.get("artifact_files") != []:
            raise ValueError("pre-launch supersession requires no artifacts")
        if any(
            field in attempt
            for field in ("superseded_by_attempt", "superseded_reason", "supersession_authorization")
        ):
            raise ValueError("pre-launch supersession metadata is already present")
        _runtime_binding(attempt, "pre-launch supersession attempt")
        recovery_marker = attempt.get(RECOVERY_MARKER_FIELD)
        if recovery_marker is not None:
            _runtime_binding(recovery_marker, "pre-launch supersession recovery marker")

        try:
            _attempt_dir, output_path = REPLY_SECURITY.validate_root_selected_attempt(
                state_path.parent,
                task_key,
                attempt_id,
                attempt.get("attempt_dir"),
                attempt.get("output_file"),
                label="pre-launch supersession",
            )
            os.lstat(output_path)
        except FileNotFoundError:
            pass
        except REPLY_SECURITY.SecurityError as exc:
            raise ValueError("pre-launch supersession paths are invalid") from exc
        except OSError as exc:
            raise ValueError("pre-launch supersession output_file cannot be inspected") from exc
        else:
            raise ValueError("pre-launch supersession requires no formal result file")

        task_token = json_pointer_token(task_key)
        attempt_path = f"/tasks/{task_token}/attempts/{attempt_index}"
        return [
            {"op": "replace", "path": f"{attempt_path}/status", "value": "superseded"},
            {"op": "add", "path": f"{attempt_path}/superseded_by_attempt", "value": superseded_by_attempt},
            {"op": "add", "path": f"{attempt_path}/superseded_reason", "value": superseded_reason.strip()},
            {
                "op": "add",
                "path": f"{attempt_path}/supersession_authorization",
                "value": json.loads(json.dumps(supersession_authorization, ensure_ascii=False)),
            },
        ]

    return _update_state(
        state_path,
        expected_revision,
        build_operations,
        _allow_prelaunch_supersession=authorization,
    )


def record_capability_unavailable(
    state_path: Path,
    expected_revision: int,
    task_key: str,
    attempt_id: str,
    missing_tools: object,
    *,
    branch: str | None = None,
) -> int:
    """Keep a live checkpoint when an agent cannot use a required tool.

    This is deliberately a metadata-only state transaction.  It does not
    finish the registered attempt, clear its running marker, mark a search as
    having no candidates, or create a replacement run.  The coordinator can
    resolve the capability and resume the same checkpoint later.
    """
    if not isinstance(task_key, str) or not task_key.strip():
        raise ValueError("task_key must be a non-empty string")
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        raise ValueError("attempt_id must be a non-empty string")
    if not isinstance(missing_tools, (list, tuple, set, frozenset)):
        raise ValueError("missing_tools must be a non-empty collection")
    normalized_tools = sorted({
        item.strip()
        for item in missing_tools
        if isinstance(item, str) and item.strip()
    })
    if not normalized_tools:
        raise ValueError("missing_tools must contain non-empty tool names")
    if branch is None:
        branch = ""
    if not isinstance(branch, str):
        raise ValueError("branch must be a string")
    branch = branch.strip()
    record = {
        "status": "blocked",
        "reason": "capability_unavailable",
        "task_key": task_key,
        "attempt_id": attempt_id,
        "branch": branch or None,
        "missing_tools": normalized_tools,
    }
    task_token = json_pointer_token(task_key)

    def build_operations(state: dict[str, Any]) -> object:
        tasks = state.get("tasks")
        running = state.get("running_tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) else None
        if not isinstance(task, dict) or not isinstance(running, list):
            raise ValueError("capability checkpoint requires tasks/running_tasks")
        if task.get("status") != "running" or task.get("selected_attempt") is not None:
            raise ValueError("capability checkpoint requires one unselected running task")
        attempts = task.get("attempts")
        attempt_matches = [
            (index, item)
            for index, item in enumerate(attempts if isinstance(attempts, list) else [])
            if isinstance(item, dict) and item.get("attempt_id") == attempt_id
        ]
        marker_matches = [
            (index, item)
            for index, item in enumerate(running)
            if isinstance(item, dict)
            and item.get("task_key") == task_key
            and item.get("attempt_id") == attempt_id
        ]
        if len(attempt_matches) != 1 or len(marker_matches) != 1:
            raise ValueError("capability checkpoint requires one matching attempt and running marker")
        _attempt_index, attempt = attempt_matches[0]
        _marker_index, marker = marker_matches[0]
        if attempt.get("status") != "running" or marker.get("status") != "running":
            raise ValueError("capability checkpoint requires running attempt and marker statuses")
        if marker.get("agent") != task.get("agent") or any(
            marker.get(field) != attempt.get(field)
            for field in ("attempt_dir", "output_file", "input_files")
        ):
            raise ValueError("capability checkpoint requires matching attempt and marker identity")
        attempt_binding = _runtime_binding(attempt, "capability checkpoint attempt")
        marker_binding = _runtime_binding(marker, "capability checkpoint marker")
        if attempt_binding != marker_binding:
            raise ValueError("capability checkpoint runtime binding does not match")

        barriers = state.get("barriers")
        if barriers is None:
            barriers = {}
        if not isinstance(barriers, dict):
            raise ValueError("state barriers must be an object")
        capability = barriers.get("capability_unavailable")
        if capability is None:
            capability = {}
        if not isinstance(capability, dict):
            raise ValueError("state capability_unavailable barrier must be an object")
        existing = capability.get(task_key)
        if existing == record:
            return _NO_STATE_CHANGE

        operations: list[dict[str, Any]] = []
        if "barriers" not in state:
            operations.append({"op": "add", "path": "/barriers", "value": {}})
        if "capability_unavailable" not in barriers:
            operations.append({
                "op": "add",
                "path": "/barriers/capability_unavailable",
                "value": {},
            })
        operation = "replace" if task_key in capability else "add"
        operations.append({
            "op": operation,
            "path": f"/barriers/capability_unavailable/{task_token}",
            "value": record,
        })
        return operations

    return update_state_checked(state_path, expected_revision, build_operations)


def clear_capability_unavailable(
    state_path: Path,
    expected_revision: int,
    task_key: str,
    attempt_id: str,
) -> int:
    """Clear the exact capability checkpoint after the required tools return.

    The live attempt and marker are revalidated before removal.  A stale or
    differently-owned barrier is never cleared by a later dispatch, so a
    resumed attempt cannot accidentally hide another task's checkpoint.
    """
    if not isinstance(task_key, str) or not task_key.strip():
        raise ValueError("task_key must be a non-empty string")
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        raise ValueError("attempt_id must be a non-empty string")
    task_token = json_pointer_token(task_key)

    def build_operations(state: dict[str, Any]) -> object:
        tasks = state.get("tasks")
        running = state.get("running_tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) else None
        if not isinstance(task, dict) or not isinstance(running, list):
            raise ValueError("capability checkpoint requires tasks/running_tasks")
        if task.get("status") != "running" or task.get("selected_attempt") is not None:
            raise ValueError("capability checkpoint requires one unselected running task")
        attempts = task.get("attempts")
        attempt_matches = [
            item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id
        ] if isinstance(attempts, list) else []
        marker_matches = [
            item for item in running
            if isinstance(item, dict)
            and item.get("task_key") == task_key
            and item.get("attempt_id") == attempt_id
        ]
        if len(attempt_matches) != 1 or len(marker_matches) != 1:
            raise ValueError("capability checkpoint requires one matching attempt and running marker")
        attempt = attempt_matches[0]
        marker = marker_matches[0]
        if attempt.get("status") != "running" or marker.get("status") != "running":
            raise ValueError("capability checkpoint requires running attempt and marker statuses")
        if marker.get("agent") != task.get("agent") or any(
            marker.get(field) != attempt.get(field)
            for field in ("attempt_dir", "output_file", "input_files")
        ):
            raise ValueError("capability checkpoint requires matching attempt and marker identity")
        if _runtime_binding(attempt, "capability checkpoint attempt") != _runtime_binding(
            marker, "capability checkpoint marker"
        ):
            raise ValueError("capability checkpoint runtime binding does not match")
        barriers = state.get("barriers")
        capability = barriers.get("capability_unavailable") if isinstance(barriers, dict) else None
        if capability is None:
            return _NO_STATE_CHANGE
        if not isinstance(capability, dict):
            raise ValueError("state capability_unavailable barrier must be an object")
        existing = capability.get(task_key)
        if existing is None:
            return _NO_STATE_CHANGE
        if (
            not isinstance(existing, dict)
            or existing.get("reason") != "capability_unavailable"
            or existing.get("task_key") != task_key
            or existing.get("attempt_id") != attempt_id
        ):
            raise ValueError("capability checkpoint belongs to a different attempt")
        return [{"op": "remove", "path": f"/barriers/capability_unavailable/{task_token}"}]

    return update_state_checked(state_path, expected_revision, build_operations)


def bind_runtime_task(
    state_path: Path,
    expected_revision: int,
    task_key: str,
    attempt_id: str,
    runtime_task_id: str,
    runtime_generation: int | None = None,
) -> int:
    """Atomically bind one returned runtime execution to one running attempt."""
    if not isinstance(task_key, str) or not task_key:
        raise ValueError("task_key must be a non-empty string")
    if not isinstance(attempt_id, str) or not attempt_id:
        raise ValueError("attempt_id must be a non-empty string")
    if not isinstance(runtime_task_id, str) or not runtime_task_id.strip():
        raise ValueError("runtime_task_id must be a non-empty string")
    if runtime_generation is not None and (
        type(runtime_generation) is not int or runtime_generation < 1
    ):
        raise ValueError("runtime_generation must be a positive integer")

    def build_operations(state: dict[str, Any]) -> object:
        tasks = state.get("tasks")
        running = state.get("running_tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) else None
        if not isinstance(task, dict) or not isinstance(running, list):
            raise ValueError("state tasks/running_tasks are invalid")
        if task.get("status") != "running" or task.get("selected_attempt") is not None:
            raise ValueError("runtime binding requires one unselected running task")
        attempts = task.get("attempts")
        attempt_matches = [
            (index, attempt)
            for index, attempt in enumerate(attempts if isinstance(attempts, list) else [])
            if isinstance(attempt, dict) and attempt.get("attempt_id") == attempt_id
        ]
        marker_matches = [
            (index, marker)
            for index, marker in enumerate(running)
            if isinstance(marker, dict)
            and marker.get("task_key") == task_key
            and marker.get("attempt_id") == attempt_id
        ]
        if len(attempt_matches) != 1 or len(marker_matches) != 1:
            raise ValueError("runtime binding requires one matching task attempt and running marker")
        attempt_index, attempt = attempt_matches[0]
        marker_index, marker = marker_matches[0]
        if attempt.get("status") != "running" or marker.get("status") != "running":
            raise ValueError("runtime binding requires running attempt and marker statuses")
        if marker.get("agent") != task.get("agent") or any(
            marker.get(field) != attempt.get(field)
            for field in ("attempt_dir", "output_file", "input_files")
        ):
            raise ValueError("runtime binding requires matching task attempt and marker identity")

        attempt_binding = _runtime_binding(attempt, f"task attempt {(task_key, attempt_id)!r}")
        marker_binding = _runtime_binding(marker, f"running task {(task_key, attempt_id)!r}")
        if attempt_binding is not None or marker_binding is not None:
            if (
                attempt_binding is None
                or marker_binding != attempt_binding
                or attempt_binding[0] != runtime_task_id
                or (
                    runtime_generation is not None
                    and attempt_binding[1] != runtime_generation
                )
            ):
                raise ValueError(
                    "task attempt is already bound to another runtime execution; create a new attempt"
                )
            return _NO_STATE_CHANGE

        executor = attempt.get("executor")
        coordinator_v7 = (
            attempt.get("contract_version") == 7
            and isinstance(executor, dict)
            and executor.get("mode") == "coordinator"
        )
        prior_generations: list[int] = []

        for prior_task_key, prior_task in tasks.items():
            if not isinstance(prior_task, dict):
                continue
            prior_attempts = prior_task.get("attempts")
            for prior_attempt in prior_attempts if isinstance(prior_attempts, list) else []:
                if (
                    prior_task_key == task_key
                    and isinstance(prior_attempt, dict)
                    and prior_attempt.get("attempt_id") == attempt_id
                ):
                    continue
                binding = _runtime_binding(
                    prior_attempt,
                    "prior task attempt "
                    f"{(prior_task_key, prior_attempt.get('attempt_id') if isinstance(prior_attempt, dict) else None)!r}",
                )
                if binding is not None and binding[0] == runtime_task_id:
                    if not (
                        coordinator_v7
                        and isinstance(prior_attempt, dict)
                        and prior_attempt.get("contract_version") == 7
                        and isinstance(prior_attempt.get("executor"), dict)
                        and prior_attempt["executor"].get("mode") == "coordinator"
                        and prior_attempt.get("status") in TERMINAL_ATTEMPT_STATUSES
                        and isinstance(prior_attempt.get("execution_ended"), dict)
                        and prior_attempt["execution_ended"].get("status") in {"completed", "cancelled", "stopped"}
                        and prior_attempt["execution_ended"].get("evidence")
                    ):
                        raise ValueError(
                            "runtime task/session is already bound to another attempt; "
                            "prior coordinator execution must be terminal and confirmed"
                        )
                    prior_generations.append(binding[1])

        for prior_marker_index, prior_marker in enumerate(running):
            if (
                isinstance(prior_marker, dict)
                and prior_marker.get("task_key") == task_key
                and prior_marker.get("attempt_id") == attempt_id
            ):
                continue
            binding = _runtime_binding(
                prior_marker, f"prior running task marker #{prior_marker_index + 1}"
            )
            if binding is not None and binding[0] == runtime_task_id:
                raise ValueError(
                    "runtime task/session still has a running marker; terminate it before takeover"
                )

        next_generation = max(prior_generations, default=0) + 1
        if runtime_generation is not None and runtime_generation != next_generation:
            raise ValueError(f"new runtime binding must use runtime_generation {next_generation}")
        requested = (runtime_task_id, next_generation)

        task_token = json_pointer_token(task_key)
        return [
            {
                "op": "add",
                "path": f"/tasks/{task_token}/attempts/{attempt_index}/runtime_task_id",
                "value": requested[0],
            },
            {
                "op": "add",
                "path": f"/tasks/{task_token}/attempts/{attempt_index}/runtime_generation",
                "value": requested[1],
            },
            {
                "op": "add",
                "path": f"/running_tasks/{marker_index}/runtime_task_id",
                "value": requested[0],
            },
            {
                "op": "add",
                "path": f"/running_tasks/{marker_index}/runtime_generation",
                "value": requested[1],
            },
        ]

    return update_state_checked(state_path, expected_revision, build_operations)


def _normalization_action_scope(
    state: dict[str, Any], material_id: str,
) -> tuple[list[str], str]:
    """Recover the action scope that governed the registered material."""
    requirements = MATERIAL_INTAKE.resolve_material_requirements(
        state, material_id, requested_actions=None, required_by=None,
    )
    actions = requirements.get("requested_actions", [])
    required_by = requirements.get("required_by", "coordinator_judgment")
    if not isinstance(actions, list):
        raise ValueError("registered material action scope is invalid")
    # An explicit empty action set is an intentional withdrawal and must not
    # fall back to an older material-level review obligation.
    # The latest specified-materials scope is also authoritative when this
    # material is outside its set.  This branch is the late-normalization
    # case: the attempt was allowed to finish, but accepting its result must
    # not resurrect Fetch/Compare from the material's older registration.
    if (
        requirements.get("inherited") is True
        or requirements.get("scope_excludes_material") is True
    ):
        return list(actions), required_by
    if actions:
        return list(actions), required_by

    coordination = state.get("coordination", {})
    obligations = coordination.get("obligations", {}) if isinstance(coordination, dict) else {}
    # register-material stores inherited action scope on its material-level
    # review obligation when no candidate was available (the usual PDF path).
    if isinstance(obligations, dict):
        for obligation in obligations.values():
            if (
                isinstance(obligation, dict)
                and obligation.get("material_id") == material_id
                and obligation.get("candidate_id") is None
                and obligation.get("action") == "review"
            ):
                candidate_actions = obligation.get("requested_actions", [])
                if isinstance(candidate_actions, list):
                    return (
                        list(candidate_actions),
                        obligation.get("required_by", required_by),
                    )
    candidates = coordination.get("candidates", {}) if isinstance(coordination, dict) else {}
    merged: list[str] = []
    if isinstance(candidates, dict):
        for candidate in candidates.values():
            if not isinstance(candidate, dict) or candidate.get("material_id") != material_id:
                continue
            for action in candidate.get("requested_actions", []):
                if action in {"resolve", "fetch", "compare"} and action not in merged:
                    merged.append(action)
    return merged, required_by


def accept_v7_attempt(
    state_path: Path,
    expected_revision: int,
    task_key: str,
    attempt_id: str,
    validate_result: Callable[[dict[str, Any], dict[str, Any], dict[str, Any], bytes], None],
) -> int:
    """Validate one immutable output under the state lock and select it once.

    The callback owns role-specific semantics.  It may read existing files but
    cannot write state; this function alone performs the selected transition.
    """
    if not callable(validate_result):
        raise ValueError("v7 acceptance requires a business validator")

    def build_operations(state: dict[str, Any]) -> object:
        tasks = state.get("tasks")
        running = state.get("running_tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) else None
        if not isinstance(task, dict) or not isinstance(running, list):
            raise ValueError("v7 acceptance requires an exact task")
        attempts = task.get("attempts")
        matches = [
            (index, attempt) for index, attempt in enumerate(attempts if isinstance(attempts, list) else [])
            if isinstance(attempt, dict) and attempt.get("attempt_id") == attempt_id
        ]
        markers = [
            (index, marker) for index, marker in enumerate(running)
            if isinstance(marker, dict) and marker.get("task_key") == task_key and marker.get("attempt_id") == attempt_id
        ]
        if len(matches) != 1 or len(markers) != 1:
            raise ValueError("v7 acceptance requires one running attempt and marker")
        attempt_index, attempt = matches[0]
        marker_index, marker = markers[0]
        if (
            attempt.get("contract_version") != 7
            or marker.get("contract_version") != 7
            or attempt.get("status") != "running"
            or marker.get("status") != "running"
            or task.get("status") != "running"
            or task.get("selected_attempt") is not None
            or marker.get("executor") != attempt.get("executor")
            or marker.get("agent") != task.get("agent")
        ):
            raise ValueError("v7 acceptance identity or status is invalid")
        attempt_binding = _runtime_binding(attempt, "v7 accepted attempt")
        marker_binding = _runtime_binding(marker, "v7 accepted marker")
        executor = attempt.get("executor")
        local_coordinator = (
            isinstance(executor, dict)
            and executor.get("mode") == "coordinator"
            and attempt_binding is None
            and marker_binding is None
        )
        if not local_coordinator and (attempt_binding is None or marker_binding != attempt_binding):
            raise ValueError("v7 specialist acceptance requires one real bound runtime")
        WORKFLOW_V7.validate_frozen_io(state_path.parent, state, attempt)
        try:
            REPLY_SECURITY.validate_root_selected_attempt(
                state_path.parent, task_key, attempt_id,
                attempt.get("attempt_dir"), attempt.get("output_file"),
                label="v7 acceptance",
            )
            snapshot = REPLY_SECURITY.read_relative(
                state_path.parent, attempt.get("output_file"), "v7 accepted result"
            )
        except REPLY_SECURITY.SecurityError as exc:
            raise ValueError("v7 accepted output is not safely readable") from exc
        validate_result(state, task, attempt, snapshot.data)
        parsed_result: dict[str, Any] | None = None
        if task.get("agent") != "report":
            try:
                parsed_value = json.loads(snapshot.data.decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError("accepted JSON result is unreadable") from exc
            if not isinstance(parsed_value, dict):
                raise ValueError("accepted JSON result must be an object")
            parsed_result = parsed_value
        else:
            manifest_relative = str(Path(attempt["attempt_dir"]) / "report.json")
            manifest = REPLY_SECURITY.read_relative(state_path.parent, manifest_relative, "accepted Report manifest")
            ops_manifest = (manifest_relative, manifest.digest)
        token = json_pointer_token(task_key)
        base = f"/tasks/{token}/attempts/{attempt_index}"
        ops: list[dict[str, Any]] = [
            {"op": "add", "path": f"{base}/result_sha256", "value": snapshot.digest},
            {"op": "replace", "path": f"{base}/status", "value": "completed"},
            {"op": "replace", "path": f"/tasks/{token}/status", "value": "completed"},
            {"op": "replace", "path": f"/tasks/{token}/selected_attempt", "value": attempt_id},
            {"op": "remove", "path": f"/running_tasks/{marker_index}"},
        ]
        if task.get("agent") == "report":
            manifest_relative, manifest_digest = ops_manifest
            ops.append({"op": "add", "path": f"{base}/report_manifest_sha256", "value": manifest_digest})
            ops.append({"op": "add", "path": f"{base}/delivery_file", "value": "report.md"})
            if manifest_relative not in attempt.get("artifact_files", []):
                ops.append({"op": "add", "path": f"{base}/artifact_files/-", "value": manifest_relative})
        if isinstance(executor, dict) and executor.get("mode") == "coordinator":
            ops.append({
                "op": "add", "path": f"{base}/execution_ended",
                "value": {"status": "completed", "evidence": "validated_result_acceptance"},
            })
        result: dict[str, Any] | None = None
        if task.get("agent") == "fetch":
            result = parsed_result
            assert isinstance(result, dict)
            fulltext = result.get("file_path")
            _path, _full, fulltext_sha = WORKFLOW_V7._regular_case_file(state_path.parent, fulltext, "accepted Fetch fulltext")
            artifact_files = attempt.get("artifact_files")
            if not isinstance(artifact_files, list):
                raise ValueError("accepted Fetch artifact_files must be an array")
            if fulltext not in artifact_files:
                ops.append({"op": "add", "path": f"{base}/artifact_files/-", "value": fulltext})
        if task.get("agent") in {"fetch", "search", "paper"} and isinstance(parsed_result, dict):
            if task.get("agent") == "fetch":
                calls = V7_BUDGET.verified_fetch_calls(parsed_result)
            elif task.get("agent") == "paper":
                api_calls = parsed_result.get("api_calls")
                if not isinstance(api_calls, dict) or any(type(value) is not int or value < 0 for value in api_calls.values()):
                    raise ValueError("accepted Paper result needs a validated API call ledger")
                calls = sum(api_calls.values())
            else:
                calls = parsed_result.get("provider_calls_used")
                if type(calls) is not int or calls < 0:
                    raise ValueError("accepted provider result needs a nonnegative provider_calls_used")
            ops.extend(V7_BUDGET.settlement_operations(
                state, attempt, base, calls,
                prior_accounted_default=attempt.get("provider_calls_used", 0) if task.get("agent") == "paper" else 0,
            ))
        coordination = state.get("coordination")
        if isinstance(coordination, dict):
            evidence_revision = coordination.get("evidence_revision", 0)
            agent = task.get("agent")
            if agent in {"fetch", "feature", "compare"} and not (isinstance(result, dict) and result.get("mode") == "material_normalization"):
                evidence_revision += 1
                ops.append({"op": "replace", "path": "/coordination/evidence_revision", "value": evidence_revision})
            if agent in {"judge", "report"}:
                basis_key = json_pointer_token(f"{task_key}/{attempt_id}")
                ops.append({"op": "add", "path": f"/coordination/selection_basis/{basis_key}", "value": evidence_revision})
            source = attempt.get("role_io", {}).get("source") if isinstance(attempt.get("role_io"), dict) else None
            candidate_id = source.get("source_candidate_id") if isinstance(source, dict) else attempt.get("candidate_id")
            action = "fetch" if agent == "fetch" else "compare" if agent == "compare" else None
            if isinstance(candidate_id, str) and action is not None:
                obligation_id = f"obl_{candidate_id}_{action}"
                obligation = coordination.get("obligations", {}).get(obligation_id) if isinstance(coordination.get("obligations"), dict) else None
                if isinstance(obligation, dict):
                    obligation_token = json_pointer_token(obligation_id)
                    ops.extend([
                        {"op": "replace", "path": f"/coordination/obligations/{obligation_token}/status", "value": "fulfilled"},
                        {"op": "add", "path": f"/coordination/obligations/{obligation_token}/evidence_task_key", "value": task_key},
                        {"op": "add", "path": f"/coordination/obligations/{obligation_token}/evidence_attempt_id", "value": attempt_id},
                    ])
        if task_key == "target_patent" and task.get("agent") == "fetch":
            assert isinstance(result, dict)
            fulltext = result.get("file_path")
            _path, _full, fulltext_sha = WORKFLOW_V7._regular_case_file(state_path.parent, fulltext, "selected target fulltext")
            ops.extend([
                {"op": "replace", "path": "/target_patent/status", "value": "success"},
                {"op": "replace", "path": "/target_patent/selected_f_attempt", "value": attempt_id},
                {"op": "replace", "path": "/target_patent/selected_result_file", "value": attempt.get("output_file")},
                {"op": "replace", "path": "/target_patent/selected_fulltext_file", "value": fulltext},
                {"op": "add", "path": "/target_patent/selected_fulltext_sha256", "value": fulltext_sha},
            ])
        if isinstance(result, dict) and result.get("mode") == "material_normalization":
            material_id = attempt.get("material_id")
            material = coordination.get("materials", {}).get(material_id) if isinstance(coordination, dict) and isinstance(coordination.get("materials"), dict) else None
            if not isinstance(material, dict):
                raise ValueError("normalization source material is missing")
            normalized_path, normalized_file, normalized_sha = WORKFLOW_V7._regular_case_file(
                state_path.parent, result.get("file_path"), "normalized material"
            )
            try:
                normalized_text = normalized_file.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise ValueError("accepted normalized material must be readable UTF-8 text") from exc
            normalization = {
                "status": "completed", "task_key": task_key, "attempt_id": attempt_id,
                "result_file": attempt["output_file"], "result_sha256": snapshot.digest,
                "normalized_file": normalized_path, "normalized_sha256": normalized_sha,
            }
            requested_actions, required_by = _normalization_action_scope(state, material_id)
            material_record = copy.deepcopy(material)
            material_record["normalization"] = normalization
            try:
                extraction = MATERIAL_INTAKE.extract_normalized_candidates(
                    material_record,
                    normalized_text,
                    normalized_path=normalized_path,
                    normalized_sha256=normalized_sha,
                    requested_actions=requested_actions,
                    required_by=required_by,
                    target_publication_number=(
                        state.get("target_patent", {}).get("publication_number")
                        if isinstance(state.get("target_patent"), dict) else None
                    ),
                )
                projected = copy.deepcopy(state)
                apply_operations(projected, ops)
                projected_material = projected["coordination"]["materials"].get(material_id)
                if not isinstance(projected_material, dict):
                    raise ValueError("normalization source material disappeared before registration")
                previous_normalization = projected_material.get("normalization")
                if isinstance(previous_normalization, dict) and previous_normalization != normalization:
                    history = projected_material.setdefault("normalization_history", [])
                    if not isinstance(history, list):
                        history = []
                        projected_material["normalization_history"] = history
                    if previous_normalization not in history:
                        history.append(copy.deepcopy(previous_normalization))
                projected_material["normalization"] = copy.deepcopy(normalization)
                transition = MATERIAL_INTAKE.register_normalized_candidates(
                    projected,
                    extraction,
                    requested_actions=requested_actions,
                    required_by=required_by,
                )
            except MATERIAL_INTAKE.MaterialIntakeError as exc:
                raise ValueError(f"normalized candidate registration rejected: {exc}") from exc
            ops.append({
                "op": "replace", "path": "/coordination",
                "value": transition["state"]["coordination"],
            })
        if task.get("agent") == "fetch" and isinstance(attempt.get("role_io"), dict):
            source = attempt["role_io"].get("source")
            candidate_id = source.get("source_candidate_id") if isinstance(source, dict) else None
            documents = state.get("documents")
            document = documents.get(candidate_id) if isinstance(documents, dict) and isinstance(candidate_id, str) else None
            if isinstance(document, dict):
                assert isinstance(result, dict)
                fulltext = result.get("file_path")
                _path, _full, fulltext_sha = WORKFLOW_V7._regular_case_file(state_path.parent, fulltext, "selected candidate fulltext")
                doc_token = json_pointer_token(candidate_id)
                ops.extend([
                    {"op": "replace", "path": f"/documents/{doc_token}/status", "value": "success"},
                    {"op": "replace", "path": f"/documents/{doc_token}/selected_f_attempt", "value": attempt_id},
                    {"op": "replace", "path": f"/documents/{doc_token}/selected_result_file", "value": attempt.get("output_file")},
                    {"op": "replace", "path": f"/documents/{doc_token}/selected_fulltext_file", "value": fulltext},
                    {"op": "add", "path": f"/documents/{doc_token}/result_sha256", "value": snapshot.digest},
                    {"op": "add", "path": f"/documents/{doc_token}/fulltext_sha256", "value": fulltext_sha},
                ])
        return ops

    return _update_state(
        state_path, expected_revision, build_operations,
        _allow_v7_accept=(task_key, attempt_id),
    )


def _optional_recovery_file(root: Path, attempt: dict[str, Any], leaf: str):
    """Read an optional attempt-local preflight file with path checks."""
    attempt_dir = attempt.get("attempt_dir")
    if not isinstance(attempt_dir, str) or not attempt_dir:
        raise ValueError("interrupted attempt paths are invalid")
    try:
        return REPLY_SECURITY.read_relative(
            root, f"{attempt_dir}/{leaf}", f"interrupted attempt {leaf}"
        )
    except REPLY_SECURITY.SecurityError:
        return None


def _is_markdown_attempt_output(task_key: object, task_agent: object, output_file: object) -> bool:
    """Recognize the registered reply/report Markdown output exceptions."""
    return (
        isinstance(output_file, str)
        and Path(output_file).suffix.casefold() == ".md"
        and (
            (task_key == "report" and task_agent == "report")
            or (task_agent == "reply" and isinstance(task_key, str) and task_key.startswith("reply:"))
        )
    )


def _validate_interrupted_preflight(
    root: Path,
    task_key: str,
    attempt_id: str,
    attempt: dict[str, Any],
    runtime_binding: tuple[str, int],
    task_agent: object,
) -> None:
    """Validate recovery metadata while leaving all attempt files untouched.

    Only the optional tracking file is parsed.  A draft may be incomplete or
    invalid because that is precisely the work the original attempt may need
    to repair.  Fetch/Search/OCR attempts that never use the result preflight
    helper remain resumable from their registered runtime and attempt paths.
    """
    try:
        REPLY_SECURITY.validate_root_selected_attempt(
            root,
            task_key,
            attempt_id,
            attempt.get("attempt_dir"),
            attempt.get("output_file"),
            label="interrupted attempt recovery",
        )
    except REPLY_SECURITY.SecurityError as exc:
        raise ValueError("interrupted attempt paths are invalid") from exc

    output_file = attempt.get("output_file")
    try:
        output_path = REPLY_SECURITY.lexical_path(root, output_file)
        output_present = output_path.exists() or output_path.is_symlink()
    except REPLY_SECURITY.SecurityError as exc:
        raise ValueError("interrupted attempt output path is invalid") from exc
    try:
        output = REPLY_SECURITY.read_relative(root, output_file, "interrupted attempt output")
    except REPLY_SECURITY.SecurityError as exc:
        if output_present:
            raise ValueError("interrupted attempt existing output is invalid") from exc
        output = None
    if output is not None:
        try:
            if _is_markdown_attempt_output(task_key, task_agent, output_file):
                REPLY_SECURITY.decode_text(output, "interrupted attempt Markdown output")
            else:
                payload = REPLY_SECURITY.parse_json(output, "interrupted attempt output")
                REPLY_SECURITY.validate_root_selected_attempt(
                    root,
                    task_key,
                    attempt_id,
                    attempt.get("attempt_dir"),
                    output_file,
                    payload=payload,
                    label="interrupted attempt output",
                )
        except REPLY_SECURITY.SecurityError as exc:
            raise ValueError("interrupted attempt existing output is invalid") from exc
        registered_hash = attempt.get("result_sha256")
        if registered_hash is not None and registered_hash != output.digest:
            raise ValueError("interrupted attempt existing output SHA-256 does not match state")
        artifacts = attempt.get("artifact_files", [])
        if not isinstance(artifacts, list) or any(
            not isinstance(item, str) or not item for item in artifacts
        ):
            raise ValueError("interrupted attempt artifact list is invalid")
        for artifact in artifacts:
            try:
                REPLY_SECURITY.read_relative(root, artifact, "interrupted attempt artifact")
            except REPLY_SECURITY.SecurityError as exc:
                raise ValueError("interrupted attempt artifact is unavailable") from exc

        # An already installed result is handed to the existing validator or
        # candidate gate.  Its preflight tracking may legitimately be in a
        # published terminal state, so it is not a condition for reactivation.
        return

    attempt_dir = attempt.get("attempt_dir")
    try:
        tracking_path = REPLY_SECURITY.lexical_path(
            root, f"{attempt_dir}/result.preflight.state.json"
        )
        tracking_present = tracking_path.exists() or tracking_path.is_symlink()
    except REPLY_SECURITY.SecurityError as exc:
        raise ValueError("interrupted attempt tracking path is invalid") from exc
    tracking = _optional_recovery_file(root, attempt, "result.preflight.state.json")
    if tracking is None and not tracking_present:
        return
    if tracking is None:
        raise ValueError("interrupted attempt tracking is invalid")
    try:
        tracking_value = REPLY_SECURITY.parse_json(
            tracking, "interrupted attempt tracking"
        )
    except REPLY_SECURITY.SecurityError as exc:
        raise ValueError("interrupted attempt tracking is invalid") from exc
    if (
        tracking_value.get("task_key") != task_key
        or tracking_value.get("attempt_id") != attempt_id
        or tracking_value.get("terminal") not in {None, "publishing"}
    ):
        raise ValueError("interrupted attempt tracking identity is not resumable")
    init_snapshot = tracking_value.get("init_snapshot")
    recorded_binding = init_snapshot.get("runtime_binding") if isinstance(init_snapshot, dict) else None
    if not isinstance(recorded_binding, dict) or (
        recorded_binding.get("runtime_task_id"),
        recorded_binding.get("runtime_generation"),
    ) != runtime_binding:
        raise ValueError("interrupted attempt tracking runtime binding does not match")
    seen_hashes = tracking_value.get("seen_hashes")
    repair_count = tracking_value.get("repair_count")
    if (
        not isinstance(seen_hashes, list)
        or any(not isinstance(item, str) or SHA256_RE.fullmatch(item) is None for item in seen_hashes)
        or len(set(seen_hashes)) != len(seen_hashes)
        or type(repair_count) is not int
        or repair_count != max(0, len(seen_hashes) - 1)
        or repair_count > 3
    ):
        raise ValueError("interrupted attempt tracking repair state is invalid")


def resume_interrupted_attempt(
    state_path: Path,
    expected_revision: int,
    task_key: str,
    attempt_id: str,
    runtime_task_id: str,
    runtime_generation: int,
) -> int:
    """Re-activate one recoverable interrupted attempt with the same runtime.

    This is the sole checked path from ``interrupted`` back to ``running``.
    It requires the exact runtime tuple already recorded on the attempt and
    restores a matching running marker atomically.  No draft, result, repair
    counter, artifact pointer or attempt identity is changed.
    """
    if not all(isinstance(value, str) and value.strip() for value in (task_key, attempt_id, runtime_task_id)):
        raise ValueError("interrupted recovery identity must use non-empty strings")
    if type(runtime_generation) is not int or runtime_generation < 1:
        raise ValueError("runtime_generation must be a positive integer")
    authorization = (task_key, attempt_id, runtime_task_id, runtime_generation)

    def build_operations(state: dict[str, Any]) -> object:
        tasks = state.get("tasks")
        running = state.get("running_tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) else None
        if not isinstance(task, dict) or not isinstance(running, list):
            raise ValueError("interrupted recovery requires tasks/running_tasks")
        if task.get("status") != "interrupted" or task.get("selected_attempt") is not None:
            raise ValueError("interrupted recovery requires an unselected interrupted task")
        attempts = task.get("attempts")
        matches = [
            (index, item)
            for index, item in enumerate(attempts if isinstance(attempts, list) else [])
            if isinstance(item, dict) and item.get("attempt_id") == attempt_id
        ]
        if len(matches) != 1:
            raise ValueError("interrupted recovery requires one exact attempt")
        attempt_index, attempt = matches[0]
        if attempt.get("status") != "interrupted":
            raise ValueError("interrupted recovery requires an interrupted attempt")
        if any(
            isinstance(item, dict) and item.get("status") == "running"
            for item in attempts if isinstance(attempts, list)
        ):
            raise ValueError("interrupted recovery requires no other running attempt")
        task_markers = [
            (index, item)
            for index, item in enumerate(running)
            if isinstance(item, dict) and item.get("task_key") == task_key
        ]
        if task_markers:
            raise ValueError("interrupted recovery requires no active marker for the task")

        binding = _runtime_binding(attempt, "interrupted recovery attempt")
        if binding != (runtime_task_id, runtime_generation):
            raise ValueError("interrupted recovery runtime tuple does not match attempt")
        # Do this under the same state lock as the status transition so a
        # concurrent writer cannot replace the recovery files between check
        # and reactivation.
        _validate_interrupted_preflight(
            state_path.parent, task_key, attempt_id, attempt, binding, task.get("agent")
        )

        agent = task.get("agent")
        if not isinstance(agent, str) or not agent:
            raise ValueError("interrupted recovery task agent is invalid")
        saved_marker = attempt.get(RECOVERY_MARKER_FIELD)
        state_has_recovery_marker = RECOVERY_MARKER_FIELD in attempt
        if saved_marker is None:
            # Older preflight tracking already captured the full marker in
            # its init snapshot.  Use that snapshot before falling back to
            # the canonical fields duplicated on the attempt.
            tracking = _optional_recovery_file(
                state_path.parent, attempt, "result.preflight.state.json"
            )
            if tracking is not None:
                try:
                    tracking_value = REPLY_SECURITY.parse_json(
                        tracking, "interrupted recovery tracking"
                    )
                except REPLY_SECURITY.SecurityError:
                    tracking_value = None
                init_snapshot = (
                    tracking_value.get("init_snapshot")
                    if isinstance(tracking_value, dict)
                    else None
                )
                if isinstance(init_snapshot, dict):
                    saved_marker = init_snapshot.get("running_marker")
        if saved_marker is None:
            # States written before marker snapshots were introduced can only
            # recover the canonical fields duplicated on the attempt.
            marker = {
                "task_key": task_key,
                "agent": agent,
                "attempt_id": attempt_id,
                "attempt_dir": attempt.get("attempt_dir"),
                "output_file": attempt.get("output_file"),
                "input_files": attempt.get("input_files"),
                "runtime_task_id": runtime_task_id,
                "runtime_generation": runtime_generation,
                "status": "running",
            }
        else:
            if not isinstance(saved_marker, dict):
                raise ValueError("interrupted recovery marker snapshot is invalid")
            marker = json.loads(json.dumps(saved_marker, ensure_ascii=False))
            if (
                marker.get("task_key") != task_key
                or marker.get("agent") != agent
                or marker.get("attempt_id") != attempt_id
                or marker.get("attempt_dir") != attempt.get("attempt_dir")
                or marker.get("output_file") != attempt.get("output_file")
                or marker.get("input_files") != attempt.get("input_files")
                or marker.get("status") != "running"
                or _runtime_binding(marker, "interrupted recovery marker") != binding
            ):
                raise ValueError("interrupted recovery marker snapshot is inconsistent")
        token = json_pointer_token(task_key)
        operations = [
            {"op": "replace", "path": f"/tasks/{token}/status", "value": "running"},
            {
                "op": "replace",
                "path": f"/tasks/{token}/attempts/{attempt_index}/status",
                "value": "running",
            },
            {"op": "add", "path": "/running_tasks/-", "value": marker},
        ]
        if state_has_recovery_marker:
            operations.append({
                "op": "remove",
                "path": f"/tasks/{token}/attempts/{attempt_index}/{RECOVERY_MARKER_FIELD}",
            })
        return operations

    return _update_state(
        state_path,
        expected_revision,
        build_operations,
        _allow_interrupted_resume=authorization,
    )


def terminalize_interrupted_report_failure(
    state_path: Path,
    expected_revision: int,
    task_key: str,
    attempt_id: str,
    runtime_task_id: str,
    runtime_generation: int,
    reason_code: str,
) -> int:
    """Close one interrupted Report attempt after coordinator role-recovery failure.

    The coordinator must have independently confirmed that the native runtime
    is terminated and that the original Report role cannot be resumed safely.
    This helper does not inspect or verify the native runtime; it only checks
    the immutable state tuple and records the coordinator's bounded reason.
    It deliberately does not reactivate the attempt, remove its recovery
    marker, or accept any output.
    """
    if task_key != "report":
        raise ValueError("interrupted Report failure requires task_key=report")
    if reason_code != REPORT_ROLE_RECOVERY_REASON:
        raise ValueError(
            f"interrupted Report failure requires reason_code={REPORT_ROLE_RECOVERY_REASON!r}"
        )
    if not all(
        isinstance(value, str) and value.strip()
        for value in (task_key, attempt_id, runtime_task_id)
    ):
        raise ValueError("interrupted Report failure identity must use non-empty strings")
    if type(runtime_generation) is not int or runtime_generation < 1:
        raise ValueError("runtime_generation must be a positive integer")
    authorization = (
        task_key,
        attempt_id,
        runtime_task_id,
        runtime_generation,
        reason_code,
    )

    def build_operations(state: dict[str, Any]) -> object:
        tasks = state.get("tasks")
        running = state.get("running_tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) else None
        if not isinstance(task, dict) or not isinstance(running, list):
            raise ValueError("interrupted Report failure requires tasks/running_tasks")
        if task.get("agent") != "report":
            raise ValueError("interrupted Report failure requires agent=report")
        if task.get("status") != "interrupted" or task.get("selected_attempt") is not None:
            raise ValueError(
                "interrupted Report failure requires an unselected interrupted task"
            )

        attempts = task.get("attempts")
        matches = [
            (index, item)
            for index, item in enumerate(attempts if isinstance(attempts, list) else [])
            if isinstance(item, dict) and item.get("attempt_id") == attempt_id
        ]
        if len(matches) != 1:
            raise ValueError("interrupted Report failure requires one exact attempt")
        attempt_index, attempt = matches[0]
        if attempt.get("status") != "interrupted":
            raise ValueError("interrupted Report failure requires an interrupted attempt")
        if any(
            isinstance(item, dict) and item.get("status") == "running"
            for item in attempts if isinstance(attempts, list)
        ):
            raise ValueError("interrupted Report failure requires no running Report attempt")
        if any(
            isinstance(item, dict) and item.get("task_key") == task_key
            for item in running
        ):
            raise ValueError("interrupted Report failure requires no running Report marker")

        binding = _runtime_binding(attempt, "interrupted Report failure attempt")
        if binding != (runtime_task_id, runtime_generation):
            raise ValueError("interrupted Report failure runtime tuple does not match attempt")
        marker = attempt.get(RECOVERY_MARKER_FIELD)
        if not isinstance(marker, dict):
            raise ValueError("interrupted Report failure requires the saved recovery marker")
        for field, expected in (
            ("task_key", task_key),
            ("agent", "report"),
            ("attempt_id", attempt_id),
            ("attempt_dir", attempt.get("attempt_dir")),
            ("output_file", attempt.get("output_file")),
            ("input_files", attempt.get("input_files")),
            ("status", "running"),
        ):
            if marker.get(field) != expected:
                raise ValueError(
                    "interrupted Report failure recovery marker does not exactly match attempt"
                )
        if _runtime_binding(marker, "interrupted Report failure recovery marker") != binding:
            raise ValueError(
                "interrupted Report failure recovery marker runtime tuple does not match"
            )
        if REPORT_ROLE_RECOVERY_FAILURE_FIELD in attempt:
            raise ValueError("interrupted Report failure reason is already recorded")
        if attempt.get("result_sha256") is not None:
            raise ValueError(
                "interrupted Report failure requires no registered result SHA-256"
            )

        output_file = attempt.get("output_file")
        if not isinstance(output_file, str) or Path(output_file).suffix.casefold() != ".md":
            raise ValueError("interrupted Report failure requires an attempt-local Markdown output")
        try:
            REPLY_SECURITY.validate_root_selected_attempt(
                state_path.parent,
                task_key,
                attempt_id,
                attempt.get("attempt_dir"),
                output_file,
                label="interrupted Report failure",
            )
            # Opening the parent through the existing descriptor-bound helper
            # protects the absent-output check from untrusted parent links.
            with REPLY_SECURITY.open_parent(
                state_path.parent, output_file, create=False
            ) as (parent_fd, leaf):
                try:
                    os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise ValueError(
                        "interrupted Report failure requires output_file to be absent"
                    )
        except REPLY_SECURITY.SecurityError as exc:
            raise ValueError("interrupted Report failure output_file is invalid") from exc

        task_token = json_pointer_token(task_key)
        attempt_path = f"/tasks/{task_token}/attempts/{attempt_index}"
        return [
            {"op": "replace", "path": f"/tasks/{task_token}/status", "value": "failed"},
            {"op": "replace", "path": f"{attempt_path}/status", "value": "failed"},
            {
                "op": "add",
                "path": f"{attempt_path}/{REPORT_ROLE_RECOVERY_FAILURE_FIELD}",
                "value": {
                    "reason_code": reason_code,
                    "coordinator_assertion": "native_runtime_terminated_role_not_recoverable",
                },
            },
        ]

    return _update_state(
        state_path,
        expected_revision,
        build_operations,
        _allow_interrupted_report_failure=authorization,
    )


def _screen_output_has_preflight_queue_pointer(
    root: Path,
    task_key: str,
    attempt_id: str,
    attempt: dict[str, Any],
) -> bool:
    """Recognize the pre-publish Screen pointer defect without changing output bytes."""
    output_file = attempt.get("output_file")
    attempt_dir = attempt.get("attempt_dir")
    if not isinstance(output_file, str) or not isinstance(attempt_dir, str):
        return False
    try:
        snapshot = REPLY_SECURITY.read_relative(root, output_file, "Screen output")
        payload = REPLY_SECURITY.parse_json(snapshot, "Screen output")
    except REPLY_SECURITY.SecurityError:
        return False
    if (
        not isinstance(payload, dict)
        or payload.get("task_key") != task_key
        or payload.get("attempt_id") != attempt_id
    ):
        return False
    draft_file = f"{attempt_dir}/result.preflight.json"
    return any(
        isinstance(item, dict) and item.get("d_result_file") == draft_file
        for field in ("need_fulltext", "optional_fulltext")
        for item in (payload.get(field) if isinstance(payload.get(field), list) else [])
    )


def _paper_output_is_terminal_failure(
    root: Path,
    task_key: str,
    attempt_id: str,
    attempt: dict[str, Any],
) -> bool:
    """Recognize a paper agent's attempt-bound MCP failure result."""
    output_file = attempt.get("output_file")
    if not isinstance(output_file, str):
        return False
    try:
        snapshot = REPLY_SECURITY.read_relative(root, output_file, "Paper output")
        payload = REPLY_SECURITY.parse_json(snapshot, "Paper output")
    except REPLY_SECURITY.SecurityError:
        return False
    if (
        not isinstance(payload, dict)
        or payload.get("task_key") != task_key
        or payload.get("attempt_id") != attempt_id
        or payload.get("status") != "failed_mcp_unavailable"
    ):
        return False
    error = payload.get("error")
    return isinstance(error, dict) and error.get("code") == "failed_mcp_unavailable"


def _fetch_output_paper_failure_snapshot(
    root: Path,
    state: dict[str, Any],
    task_key: str,
    attempt_id: str,
    task: dict[str, Any],
    attempt: dict[str, Any],
) -> Any | None:
    """Preserve a validated, identity-bound paper acquisition failure.

    Paper DOI Fetches can finish with a real Anna/download failure after the
    result JSON has been written.  This is distinct from a Paper search MCP
    failure, but it is still a terminal Fetch result and must not remain
    indefinitely marked ``running``.
    """
    if task.get("agent") != "fetch" or task.get("mode") != "paper_doi":
        return None
    output_file = attempt.get("output_file")
    if not isinstance(output_file, str) or not output_file:
        return None
    try:
        snapshot = REPLY_SECURITY.read_relative(root, output_file, "Paper Fetch failure")
        payload = REPLY_SECURITY.parse_json(snapshot, "Paper Fetch failure")
        if (
            not isinstance(payload, dict)
            or payload.get("task_key") != task_key
            or payload.get("attempt_id") != attempt_id
            or payload.get("task_id") != state.get("task_id")
            or payload.get("mode") != "paper_doi"
            or payload.get("status") != "failed"
            or not isinstance(payload.get("error_code"), str)
            or not payload["error_code"].strip()
            or not isinstance(payload.get("error"), str)
            or not payload["error"].strip()
            or payload.get("method") is not None
            or payload.get("file_path") is not None
            or payload.get("char_count") is not None
            or payload.get("downloaded_file") is not None
        ):
            return None
        for field in ("doc_id", "external_doc_id", "source_type", "doi", "title"):
            expected = task.get(field)
            if expected is not None and payload.get(field) != expected:
                return None
        identity = payload.get("identity_check")
        if (
            not isinstance(identity, dict)
            or identity.get("status") not in {"failed", "unverified"}
            or identity.get("expected_title") != task.get("title")
            or identity.get("observed_title") is not None
            or identity.get("observed_doi") is not None
            or not isinstance(identity.get("evidence"), str)
            or not identity["evidence"].strip()
        ):
            return None
        validator = _load_report_validator()
        errors: list[str] = []
        validator.validate_fetch_attempt(
            root,
            root / attempt["attempt_dir"],
            root / output_file,
            task_key,
            attempt_id,
            attempt,
            payload,
            errors,
            state,
        )
        if validator._hard_validation_errors(errors):
            return None
        after = REPLY_SECURITY.read_relative(root, output_file, "Paper Fetch failure")
        return snapshot if snapshot.digest == after.digest else None
    except (OSError, ValueError, TypeError, KeyError, REPLY_SECURITY.SecurityError):
        return None


_REPORT_VALIDATOR: Any | None = None
_WEB_SEARCH_VALIDATOR: Any | None = None


def _load_report_validator() -> Any:
    """Load the existing strict Report validator only when this gate is used."""
    global _REPORT_VALIDATOR
    if _REPORT_VALIDATOR is None:
        validator_spec = importlib.util.spec_from_file_location(
            "workflow_report_validator_for_terminalization",
            ROOT / "scripts" / "validate_workflow_contract.py",
        )
        if validator_spec is None or validator_spec.loader is None:
            raise ValueError("Report validator is unavailable")
        validator = importlib.util.module_from_spec(validator_spec)
        validator_spec.loader.exec_module(validator)
        _REPORT_VALIDATOR = validator
    return _REPORT_VALIDATOR


def _load_web_search_validator() -> Any:
    """Load the existing strict contract-6 WebSearch validator lazily."""
    global _WEB_SEARCH_VALIDATOR
    if _WEB_SEARCH_VALIDATOR is None:
        validator_spec = importlib.util.spec_from_file_location(
            "workflow_web_search_validator_for_terminalization",
            ROOT / "scripts" / "web_search_fallback.py",
        )
        if validator_spec is None or validator_spec.loader is None:
            raise ValueError("WebSearch validator is unavailable")
        validator = importlib.util.module_from_spec(validator_spec)
        validator_spec.loader.exec_module(validator)
        _WEB_SEARCH_VALIDATOR = validator
    return _WEB_SEARCH_VALIDATOR


def _report_output_is_invalid_draft(
    root: Path,
    task_key: str,
    attempt_id: str,
    task: dict[str, Any],
    attempt: dict[str, Any],
    state: dict[str, Any],
) -> bool:
    """Recognize one bound Report draft that the strict validator rejects.

    This is deliberately narrower than a generic existing-output exception:
    only the root Report task is eligible, its registered output hash must
    match the immutable Markdown bytes, and the existing strict Report
    validator must reproduce at least one error.  A valid report therefore
    cannot be terminalized through this path.
    """
    if task_key != "report" or task.get("agent") != "report":
        return False
    output_file = attempt.get("output_file")
    registered_hash = attempt.get("result_sha256")
    if (
        not isinstance(output_file, str)
        or Path(output_file).suffix.casefold() != ".md"
        or not isinstance(registered_hash, str)
        or SHA256_RE.fullmatch(registered_hash) is None
    ):
        return False
    try:
        _attempt_dir, output_path = REPLY_SECURITY.validate_root_selected_attempt(
            root,
            task_key,
            attempt_id,
            attempt.get("attempt_dir"),
            output_file,
            label="Report terminalization output",
        )
        before = REPLY_SECURITY.read_relative(root, output_file, "Report terminalization output")
        if before.digest != registered_hash:
            return False
        validator = _load_report_validator()
        errors: list[str] = []
        validator.validate_report_markdown(
            output_path,
            errors,
            state=state,
            task_dir=root,
            strict=True,
        )
        after = REPLY_SECURITY.read_relative(root, output_file, "Report terminalization output")
        return before.digest == after.digest and bool(errors)
    except (OSError, ValueError, REPLY_SECURITY.SecurityError):
        return False


def _fetch_output_web_history_service_failure_snapshot(
    root: Path,
    task_key: str,
    attempt_id: str,
    attempt: dict[str, Any],
    task: dict[str, Any] | None = None,
) -> Any | None:
    """Recognize one attempt-bound Fetch failure with no successful evidence.

    This is deliberately narrower than a generic failed Fetch result.  The
    output already exists, so terminalization may only preserve it when the
    result identifies the exact attempt and reports the observed Web History
    service failure before any body or receipt was produced.
    """
    if task is not None and task.get("agent") != "fetch":
        return None
    output_file = attempt.get("output_file")
    if not isinstance(output_file, str):
        return None
    try:
        snapshot = REPLY_SECURITY.read_relative(root, output_file, "Fetch output")
        payload = REPLY_SECURITY.parse_json(snapshot, "Fetch output")
    except REPLY_SECURITY.SecurityError:
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("task_key") != task_key
        or payload.get("attempt_id") != attempt_id
        or payload.get("status") != "failed"
        or payload.get("error_code") != "web_history_service_failure"
        or payload.get("mode") != "external_document"
        or payload.get("source_type") != "web_search"
    ):
        return None

    # When state carries the corresponding identity fields, bind them too;
    # older fixtures may omit these optional task metadata fields.
    if task is not None:
        for result_field, task_field in (
            ("task_id", "doc_id"),
            ("external_doc_id", "external_doc_id"),
            ("mode", "mode"),
            ("source_type", "source_type"),
        ):
            expected = task.get(task_field)
            if expected is not None and payload.get(result_field) != expected:
                return None

    # A typed service failure is preservable only before a successful body or
    # archive receipt exists.  Null/absent fields are acceptable; any pointer
    # or hash for a successful body/receipt makes the result ineligible.
    for field in (
        "file_path",
        "char_count",
        "content_sha256",
        "fulltext_file",
        "fulltext_sha256",
        "selected_fulltext_file",
        "selected_fulltext_sha256",
        "ocr_bridge",
        "archive_evidence",
        "receipt_file",
        "receipt_sha256",
        "receipt_path",
        "receipt_hash",
        "result_file",
        "result_sha256",
        "selected_snapshot_id",
        "selected_snapshot",
    ):
        if payload.get(field) is not None:
            return None
    return snapshot


def _web_search_output_service_failure_snapshot(
    root: Path,
    task_key: str,
    attempt_id: str,
    task: dict[str, Any],
    attempt: dict[str, Any],
    state: dict[str, Any],
) -> Any | None:
    """Recognize one strictly validated, bound WebSearch service failure.

    The native runtime can publish a typed WebSearch failure before its
    terminal task transition is persisted.  Preserve that immutable result
    only through the exact-runtime terminalization path: validate a terminal
    projection with the existing contract-6 validator, then re-read the
    bytes before returning the digest to the caller.  No result or receipt is
    rewritten here.
    """
    if task.get("agent") != "search" or task.get("search_source") not in {"web", "web_search"}:
        return None
    output_file = attempt.get("output_file")
    if not isinstance(output_file, str) or not output_file:
        return None
    registered_hash = attempt.get("result_sha256")
    if registered_hash is not None and (
        not isinstance(registered_hash, str) or SHA256_RE.fullmatch(registered_hash) is None
    ):
        return None
    try:
        _attempt_dir, output_path = REPLY_SECURITY.validate_root_selected_attempt(
            root,
            task_key,
            attempt_id,
            attempt.get("attempt_dir"),
            output_file,
            label="WebSearch terminalization output",
        )
        before = REPLY_SECURITY.read_relative(root, output_file, "WebSearch terminalization output")
        if registered_hash is not None and before.digest != registered_hash:
            return None
        payload = REPLY_SECURITY.parse_json(before, "WebSearch terminalization output")
    except (OSError, ValueError, REPLY_SECURITY.SecurityError):
        return None

    if not isinstance(payload, dict) or (
        payload.get("task_key") != task_key
        or payload.get("attempt_id") != attempt_id
        or payload.get("provider_status") != "error"
        or payload.get("status") != "failed"
        or payload.get("outcome") != "service_failure"
    ):
        return None

    # Validate the published result against a throwaway terminal projection.
    # The persisted state is still running until the exact-runtime operation
    # below commits; passing the live state directly would therefore make the
    # strict WebSearch validator reject an otherwise valid terminal result.
    projected = json.loads(json.dumps(state, ensure_ascii=False))
    projected_tasks = projected.get("tasks")
    projected_task = projected_tasks.get(task_key) if isinstance(projected_tasks, dict) else None
    if not isinstance(projected_task, dict):
        return None
    projected_attempts = projected_task.get("attempts")
    projected_matches = [
        item for item in projected_attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id
    ] if isinstance(projected_attempts, list) else []
    if len(projected_matches) != 1:
        return None
    projected_attempt = projected_matches[0]
    projected_task["status"] = "failed"
    projected_task["selected_attempt"] = None
    projected_attempt["status"] = "failed"

    round_id = payload.get("round_id")
    rounds = projected.get("web_search_rounds")
    round_state = rounds.get(round_id) if isinstance(rounds, dict) and isinstance(round_id, str) else None
    if not isinstance(round_state, dict):
        return None
    round_state["status"] = "failed"
    goal = payload.get("search_goal")
    if goal == "novelty_search":
        loops = projected.get("web_search_loops")
        loop = loops.get("novelty_search") if isinstance(loops, dict) else None
        if not isinstance(loop, dict):
            return None
        loop.update(
            status="failed",
            provider_status=payload.get("provider_status"),
            outcome=payload.get("outcome"),
        )
    elif goal == "gap_search":
        route_id = payload.get("gap_route_id")
        routes = projected.get("gap_source_routes")
        route = routes.get(route_id) if isinstance(routes, dict) and isinstance(route_id, str) else None
        progress = route.get("source_progress") if isinstance(route, dict) else None
        if not isinstance(progress, dict):
            return None
        progress["web"] = "failed"
    else:
        return None

    try:
        validator = _load_web_search_validator()
        errors: list[str] = []
        validator.validate_web_search_result(
            root,
            root / str(projected_attempt.get("attempt_dir")),
            output_path,
            task_key,
            attempt_id,
            projected_task,
            projected_attempt,
            projected,
            payload,
            errors,
        )
        if errors:
            return None
        if projected_attempt.get("contract_version", state.get("contract_version")) == 7:
            calls = payload.get("provider_calls_used")
            queries = payload.get("queries")
            local_zero = validator.is_local_missing_credential_result(root, projected_attempt, payload)
            if not (local_zero and (calls is None or (type(calls) is int and calls == 0))) and (
                type(calls) is not int or not isinstance(queries, list) or calls != len(queries)
            ):
                return None
        after = REPLY_SECURITY.read_relative(root, output_file, "WebSearch terminalization output")
    except (OSError, ValueError, TypeError, KeyError, REPLY_SECURITY.SecurityError):
        return None
    return before if before.digest == after.digest else None


def _fetch_output_is_web_history_service_failure(
    root: Path,
    task_key: str,
    attempt_id: str,
    attempt: dict[str, Any],
    task: dict[str, Any] | None = None,
) -> bool:
    return _fetch_output_web_history_service_failure_snapshot(
        root, task_key, attempt_id, attempt, task
    ) is not None


def _fetch_output_patent_failure_snapshot(
    root: Path,
    task_key: str,
    attempt_id: str,
    task: dict[str, Any],
    attempt: dict[str, Any],
    state: dict[str, Any],
) -> Any | None:
    """Preserve a validated, identity-bound patent acquisition failure.

    A specialist can finish normally with no fulltext. Such a business
    failure still needs the exact-runtime terminalization gate; it must not
    be relabeled completed or have its immutable output removed to proceed.
    """
    if task.get("agent") != "fetch" or task.get("mode") not in {"target_patent", "comparative_docs"}:
        return None
    try:
        snapshot = REPLY_SECURITY.read_relative(root, attempt.get("output_file"), "Fetch patent failure")
        payload = REPLY_SECURITY.parse_json(snapshot, "Fetch patent failure")
        if not isinstance(payload, dict) or payload.get("status") != "failed":
            return None
        if payload.get("mode") != task.get("mode") or payload.get("file_path") is not None or payload.get("char_count") is not None:
            return None
        if not isinstance(payload.get("error"), str) or not payload["error"].strip():
            return None
        for field in ("doc_id", "input_origin", "batch_id", "source_round_id", "search_goal", "d_result_file"):
            for owner in (task, attempt):
                if field in owner and payload.get(field) != owner[field]:
                    return None
        # Comparative task_id is canonical task_info publication identity,
        # checked by the Fetch validator; the workflow's task_id may be a
        # separate case label. Target dispatch uses state task_id directly.
        if task.get("mode") == "target_patent" and payload.get("task_id") != state.get("task_id"):
            return None
        validator = _load_report_validator()
        errors: list[str] = []
        validator.validate_fetch_attempt(
            root, root / attempt["attempt_dir"], root / attempt["output_file"],
            task_key, attempt_id, attempt, payload, errors, state,
        )
        if validator._hard_validation_errors(errors):
            return None
        after = REPLY_SECURITY.read_relative(root, attempt["output_file"], "Fetch patent failure")
        return snapshot if snapshot.digest == after.digest else None
    except (OSError, ValueError, TypeError, KeyError, REPLY_SECURITY.SecurityError):
        return None


def _fetch_output_web_failure_snapshot(
    root: Path,
    task_key: str,
    attempt_id: str,
    task: dict[str, Any],
    attempt: dict[str, Any],
    state: dict[str, Any],
) -> tuple[Any, dict[str, Any] | None] | None:
    """Recognize one bound Web Fetch output for explicit failure closure.

    This path is intentionally narrower than the historical service-failure
    predicate above.  The coordinator must first register the immutable
    result hash and every attempt artifact.  A strict Fetch validation pass
    then either proves a real ``failed`` result or produces the machine-owned
    hard errors that quarantine an invalid ``partial``/``unverified`` result.
    No caller-provided failure reason is accepted and no evidence is selected.
    """
    if (
        task.get("agent") != "fetch"
        or task.get("mode") != "external_document"
        or task.get("source_type") != "web_search"
        or task.get("selected_attempt") is not None
        or FETCH_VALIDATION_REJECTION_FIELD in attempt
    ):
        return None
    output_file = attempt.get("output_file")
    registered_hash = attempt.get("result_sha256")
    artifact_files = attempt.get("artifact_files")
    if (
        not isinstance(output_file, str)
        or not output_file
        or not isinstance(registered_hash, str)
        or SHA256_RE.fullmatch(registered_hash) is None
        or not isinstance(artifact_files, list)
        or any(not isinstance(item, str) or not item for item in artifact_files)
        or len(artifact_files) != len(set(artifact_files))
    ):
        return None
    try:
        _attempt_dir, output_path = REPLY_SECURITY.validate_root_selected_attempt(
            root,
            task_key,
            attempt_id,
            attempt.get("attempt_dir"),
            output_file,
            label="Web Fetch terminalization output",
        )
        before = REPLY_SECURITY.read_relative(root, output_file, "Web Fetch terminalization output")
        if before.digest != registered_hash:
            return None
        payload = REPLY_SECURITY.parse_json(before, "Web Fetch terminalization output")
        if not isinstance(payload, dict):
            return None
        if (
            payload.get("task_key") != task_key
            or payload.get("attempt_id") != attempt_id
            or payload.get("mode") != "external_document"
            or payload.get("source_type") != "web_search"
            or not isinstance(payload.get("web_search_binding"), dict)
            or payload.get("file_path") is not None
            or payload.get("fulltext_file") is not None
            or payload.get("selected_fulltext_file") is not None
            or payload.get("content_file") is not None
            or payload.get("status") not in {"failed", "partial", "unverified"}
        ):
            return None
        # Result identity is owned by the registered task/attempt.  Compare
        # fields only when the state carries them so older compatible states
        # retain the same narrow lifecycle path.
        for owner in (task, attempt):
            for field in (
                "external_doc_id", "doc_id", "mode", "source_type",
                "source_path", "round_id", "search_goal",
            ):
                if (
                    field in owner
                    and owner.get(field) is not None
                    and field in payload
                    and payload.get(field) != owner.get(field)
                ):
                    return None
        binding = payload["web_search_binding"]
        for owner in (task, attempt):
            if owner.get("round_id") is not None and binding.get("round_id") != owner.get("round_id"):
                return None
            if owner.get("source_path") is not None and binding.get("url") != owner.get("source_path"):
                return None
        for artifact in artifact_files:
            REPLY_SECURITY.read_relative(root, artifact, "Web Fetch terminalization artifact")

        validator = _load_report_validator()
        errors: list[str] = []
        validator.validate_fetch_attempt(
            root,
            output_path.parent,
            output_path,
            task_key,
            attempt_id,
            attempt,
            payload,
            errors,
            state,
        )
        hard_errors = validator._hard_validation_errors(errors)
        status = payload.get("status")
        if status == "failed":
            if errors:
                return None
            rejection = None
        elif status in {"partial", "unverified"}:
            if not hard_errors:
                return None
            rejection = {
                "validator": "validate_fetch_attempt",
                "classification": "hard_validation_errors",
                "errors": list(errors),
                "hard_errors": list(hard_errors),
            }
        else:
            return None
        after = REPLY_SECURITY.read_relative(root, output_file, "Web Fetch terminalization output")
        if before.digest != after.digest:
            return None
        return before, rejection
    except (OSError, ValueError, TypeError, KeyError, REPLY_SECURITY.SecurityError):
        return None


def _v7_terminal_business_operations(
    state_path: Path,
    state: dict[str, Any],
    task_key: str,
    task: dict[str, Any],
    attempt: dict[str, Any],
    attempt_index: int,
    terminal_status: str,
    *,
    official_data: bytes | None,
    validated_failure: dict[str, Any] | None,
    failure_validated: bool,
    no_provider_call_started: bool = False,
) -> list[dict[str, Any]]:
    """Apply the same role effects and call accounting after either execution mode ends."""
    token = json_pointer_token(task_key)
    base = f"/tasks/{token}/attempts/{attempt_index}"
    operations: list[dict[str, Any]] = []
    result = json.loads(official_data.decode("utf-8")) if official_data is not None and failure_validated else None
    if task.get("agent") == "paper" and isinstance(result, dict):
        receipts = validated_failure.get("paper_evidence_artifacts") if isinstance(validated_failure, dict) else None
        manifest = result.get("evidence_manifest")
        if (result.get("status") != "failed_mcp_unavailable" or not isinstance(receipts, list)
                or not receipts or receipts != manifest):
            raise ValueError("failed Paper evidence was not validated before terminalization")
        for receipt in receipts:
            if not isinstance(receipt, dict) or set(receipt) != {"path", "sha256"}:
                raise ValueError("failed Paper receipt is invalid")
            snapshot = REPLY_SECURITY.read_relative(state_path.parent, receipt["path"], "failed Paper capture")
            if snapshot.digest != receipt["sha256"]:
                raise ValueError("failed Paper capture bytes changed")
        round_id = attempt.get("paper_round_id")
        paper_round = state.get("paper_rounds", {}).get(round_id) if isinstance(round_id, str) else None
        if (not isinstance(paper_round, dict) or paper_round.get("paper_task_key") != task_key
                or result.get("round_id") != round_id
                or result.get("paper_search_goal") != paper_round.get("search_goal")
                or paper_round.get("status") not in {"registered", "running"}):
            raise ValueError("failed Paper round is not the running attempt's source")
        goal = paper_round["search_goal"]
        loop = state.get("paper_search_loops", {}).get(goal)
        route_id = paper_round.get("gap_route_id")
        if not isinstance(loop, dict):
            raise ValueError("failed Paper loop is not bound to this round")
        prior_id = loop.get("round_id")
        if prior_id not in {None, round_id}:
            prior_round = state.get("paper_rounds", {}).get(prior_id)
            prior_route_id = prior_round.get("gap_route_id") if isinstance(prior_round, dict) else None
            prior_route = state.get("gap_source_routes", {}).get(prior_route_id)
            prior_keys = {
                key for key, prior_task in state.get("tasks", {}).items()
                if isinstance(prior_task, dict) and prior_task.get("agent") in {"paper", "pscreen"}
                and prior_task.get("paper_round_id", prior_task.get("round_id")) == prior_id
            }
            if (loop.get("status") not in {"completed", "failed", "blocked"}
                    or not isinstance(prior_round, dict) or prior_round.get("source") != "paper"
                    or prior_round.get("search_goal") != goal
                    or prior_round.get("status") not in {"completed", "failed", "blocked", "abandoned"}
                    or (prior_route_id is not None and (
                        prior_route_id == route_id or not isinstance(prior_route, dict)
                        or prior_route.get("status") not in {"completed", "superseded"}))
                    or (route_id is not None and prior_route_id is None)
                    or any(isinstance(marker, dict) and marker.get("task_key") in prior_keys
                           for marker in state.get("running_tasks", []))
                    or any(state["tasks"][key].get("status") == "running"
                           or any(isinstance(item, dict) and item.get("status") == "running"
                                  for item in state["tasks"][key].get("attempts", [])) for key in prior_keys)):
                raise ValueError("failed Paper loop cannot replace an active or inconsistent prior source")
        operations.extend([
            {"op": "replace", "path": f"{base}/artifact_files", "value": [item["path"] for item in receipts]},
            {"op": "add", "path": f"{base}/paper_evidence_artifacts", "value": receipts},
            {"op": "replace", "path": f"/paper_rounds/{json_pointer_token(round_id)}/status", "value": "failed"},
            {"op": "replace", "path": f"/paper_search_loops/{json_pointer_token(goal)}", "value": {
                "status": "failed", "round_id": round_id,
                "termination_reason": "failed_mcp_unavailable", "coverage_complete": False,
            }},
        ])
        if isinstance(route_id, str):
            result_sha = hashlib.sha256(official_data).hexdigest()
            transitioned = V7_GAP.prepare_source_transition(
                state_path, state, route_id, "paper", round_id, "failed",
                "validated Paper MCP failure",
                terminal_receipt={
                    "task_key": task_key, "attempt_id": attempt["attempt_id"],
                    "result_file": attempt["output_file"], "result_sha256": result_sha,
                },
            )
            operations.extend([
                {"op": "replace", "path": f"/gap_source_routes/{json_pointer_token(route_id)}", "value": transitioned["route"]},
                {"op": "replace", "path": "/coverage_gap_exists", "value": transitioned["coverage_gap_exists"]},
                {"op": "replace", "path": "/search_work_pending", "value": transitioned["search_work_pending"]},
                {"op": "add", "path": "/coordination/decisions/-", "value": {
                    "kind": "advance_gap_route", "gap_route_id": route_id,
                    "source": "paper", "round_id": round_id, "source_status": "failed",
                    "task_key": task_key, "attempt_id": attempt["attempt_id"],
                    "result_file": attempt["output_file"], "result_sha256": result_sha,
                    "outcome": transitioned["outcome"], "next_source": transitioned["next_source"],
                    "reason": "validated Paper MCP failure",
                }},
            ])
        operations.extend(V7_BUDGET.settlement_operations(
            state, attempt, base, 0, prior_accounted_default=attempt.get("provider_calls_used", 0),
        ))
    elif task.get("agent") == "search" and task.get("search_source") in {"web", "web_search"} and isinstance(result, dict):
        calls = result.get("provider_calls_used")
        validator = _load_web_search_validator()
        local_zero = validator.is_local_missing_credential_result(state_path.parent, attempt, result)
        if local_zero and calls is None:
            calls = 0
        queries = result.get("queries")
        if not (local_zero and type(calls) is int and calls == 0) and (
            type(calls) is not int or not isinstance(queries, list) or calls != len(queries)
        ):
            raise ValueError("failed WebSearch provider call count is invalid")
        operations.extend(V7_BUDGET.settlement_operations(state, attempt, base, calls))
    elif task.get("agent") == "fetch" and isinstance(result, dict):
        operations.extend(V7_BUDGET.settlement_operations(
            state, attempt, base, V7_BUDGET.verified_fetch_calls(result),
        ))
    elif V7_BUDGET.can_call_provider(task.get("agent"), attempt.get("role_io")):
        hard = state.get("coordination", {}).get("policy", {}).get("hard", {})
        limit = hard.get("provider_call_budget") if isinstance(hard, dict) else None
        fallback_allowance = (
            max(0, limit - state.get("provider_calls_used", 0) - V7_BUDGET.unresolved_reservations(state))
            if type(limit) is int else None
        )
        operations.extend(V7_BUDGET.unresolved_operations(
            attempt, base, no_call_proven=no_provider_call_started,
            fallback_allowance=fallback_allowance,
        ))
    if task.get("agent") == "fetch":
        if task_key == "target_patent":
            operations.append({"op": "replace", "path": "/target_patent/status", "value": terminal_status})
        else:
            source = attempt.get("source")
            candidate_id = source.get("source_candidate_id") if isinstance(source, dict) else None
            document = state.get("documents", {}).get(candidate_id) if isinstance(state.get("documents"), dict) else None
            if isinstance(document, dict):
                operations.append({"op": "replace", "path": f"/documents/{json_pointer_token(candidate_id)}/status", "value": terminal_status})
    return operations


def end_local_v7_execution(
    state_path: Path,
    expected_revision: int,
    task_key: str,
    attempt_id: str,
    terminal_status: str,
    failure_code: str,
    reason: str,
    *,
    evidence_path: str | None = None,
    evidence_sha256: str | None = None,
    provider_calls_not_started: bool = False,
    validate_failed_result: Callable[[dict[str, Any], dict[str, Any], dict[str, Any], bytes], dict[str, Any] | None] | None = None,
) -> int:
    """End one coordinator-owned execution without claiming native session exit."""
    if terminal_status not in {"failed", "interrupted"}:
        raise ValueError("local execution terminal_status must be failed or interrupted")
    if not all(isinstance(item, str) and item.strip() for item in (task_key, attempt_id, failure_code, reason)):
        raise ValueError("local execution ending requires identity, failure_code, and reason")
    if (evidence_path is None) != (evidence_sha256 is None):
        raise ValueError("local execution evidence path and SHA-256 must be paired")
    if type(provider_calls_not_started) is not bool:
        raise ValueError("provider_calls_not_started must be boolean")

    def build(state: dict[str, Any]) -> list[dict[str, Any]]:
        task = state.get("tasks", {}).get(task_key)
        attempts = task.get("attempts") if isinstance(task, dict) else None
        matches = [(index, item) for index, item in enumerate(attempts or []) if isinstance(item, dict) and item.get("attempt_id") == attempt_id]
        markers = [(index, item) for index, item in enumerate(state.get("running_tasks", [])) if isinstance(item, dict) and item.get("task_key") == task_key and item.get("attempt_id") == attempt_id]
        if len(matches) != 1 or len(markers) != 1 or not isinstance(task, dict) or task.get("selected_attempt") is not None:
            raise ValueError("local ending requires one unselected registered attempt and marker")
        attempt_index, attempt = matches[0]
        marker_index, marker = markers[0]
        executor = attempt.get("executor")
        if attempt.get("contract_version") != 7 or not isinstance(executor, dict) or executor.get("mode") != "coordinator" or marker.get("executor") != executor:
            raise ValueError("only a v7 coordinator execution can end locally")
        if attempt.get("status") != "running" or marker.get("status") != "running" or task.get("status") != "running":
            raise ValueError("local execution is not running")
        output_digest = None
        validated_failure = None
        output = state_path.parent / attempt.get("output_file", "")
        if output.exists() or output.is_symlink():
            if provider_calls_not_started:
                raise ValueError("provider_calls_not_started requires no official result")
            if terminal_status != "failed" or not callable(validate_failed_result):
                raise ValueError("official result exists; validate/accept or record maintenance instead")
            try:
                official = REPLY_SECURITY.read_relative(
                    state_path.parent, attempt.get("output_file"), "failed v7 official result"
                )
            except REPLY_SECURITY.SecurityError as exc:
                raise ValueError("failed official result is not safely readable") from exc
            validated_failure = validate_failed_result(state, task, attempt, official.data)
            after_validation = REPLY_SECURITY.read_relative(
                state_path.parent, attempt.get("output_file"), "failed v7 official result"
            )
            if after_validation.digest != official.digest:
                raise ValueError("failed official result changed during validation")
            output_digest = official.digest
        elif task.get("agent") == "paper" and failure_code == "failed_mcp_unavailable":
            raise ValueError("Paper MCP-unavailable failure requires an official zero-call result and capture")
        if provider_calls_not_started:
            if ("runtime_task_id" in attempt or "runtime_generation" in attempt
                    or attempt.get("provider_calls_used", 0) != 0
                    or attempt.get("provider_calls_accounted", 0) != 0
                    or attempt.get("artifact_files")
                    or attempt.get("retrieval_artifacts")
                    or attempt.get("paper_evidence_artifacts")):
                raise ValueError("provider_calls_not_started conflicts with runtime or registered provider evidence")
        evidence_digest = None
        if evidence_path is not None:
            snapshot = REPLY_SECURITY.read_relative(state_path.parent, evidence_path, "local execution failure evidence")
            if snapshot.digest != evidence_sha256:
                raise ValueError("local execution evidence hash mismatch")
            evidence_digest = snapshot.digest
        failure = hashlib.sha256(json.dumps({
            "failure_code": failure_code.strip(),
            "provider_calls_not_started": provider_calls_not_started,
            "evidence_sha256": evidence_digest,
            "result_sha256": output_digest,
            "reason": reason.strip() if evidence_digest is None else None,
        }, sort_keys=True).encode("utf-8")).hexdigest()
        token = json_pointer_token(task_key)
        ending = {
            "status": "cancelled" if terminal_status == "interrupted" else "stopped",
            "evidence": "local coordinator execution ended",
            "reason": reason.strip(),
            "failure_code": failure_code.strip(),
            "provider_calls_not_started": provider_calls_not_started,
            **({"evidence_path": evidence_path, "evidence_sha256": evidence_digest} if evidence_digest else {}),
            **({"result_file": attempt["output_file"], "result_sha256": output_digest} if output_digest else {}),
        }
        operations = [
            {"op": "replace", "path": f"/tasks/{token}/status", "value": terminal_status},
            {"op": "replace", "path": f"/tasks/{token}/attempts/{attempt_index}/status", "value": terminal_status},
            {"op": "add", "path": f"/tasks/{token}/attempts/{attempt_index}/failure_signature", "value": failure},
            {"op": "add", "path": f"/tasks/{token}/attempts/{attempt_index}/execution_ended", "value": ending},
            {"op": "remove", "path": f"/running_tasks/{marker_index}"},
            {"op": "add", "path": "/coordination/decisions/-", "value": {
                "kind": "end_local_execution", "task_key": task_key,
                "attempt_id": attempt_id, "terminal_status": terminal_status,
                "failure_signature": failure, "reason": reason.strip(),
                "provider_calls_not_started": provider_calls_not_started,
            }},
        ]
        if output_digest is not None:
            operations.append({"op": "add", "path": f"/tasks/{token}/attempts/{attempt_index}/result_sha256", "value": output_digest})
        operations.extend(_v7_terminal_business_operations(
            state_path, state, task_key, task, attempt, attempt_index, terminal_status,
            official_data=official.data if output_digest is not None else None,
            validated_failure=validated_failure, failure_validated=output_digest is not None,
            no_provider_call_started=provider_calls_not_started,
        ))
        return operations

    return _update_state(
        state_path, expected_revision, build,
        _allow_v7_local_terminalization=(task_key, attempt_id, terminal_status),
    )


def _prelaunch_digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _validate_prelaunch_failure_transition(
    before: dict[str, Any], after: dict[str, Any],
    authorization: tuple[str, str, str] | None,
) -> None:
    """A retry exception must originate in the checked pre-launch transaction."""
    if authorization is None and not any(
        isinstance(attempt, dict) and "prelaunch_failure" in attempt
        for state in (before, after)
        for task in (state.get("tasks", {}).values() if isinstance(state.get("tasks"), dict) else [])
        for attempt in (task.get("attempts", []) if isinstance(task, dict) and isinstance(task.get("attempts"), list) else [])
    ):
        return
    old_attempts = WORKFLOW_V7._attempts(before)
    new_attempts = WORKFLOW_V7._attempts(after)
    for key, old in old_attempts.items():
        if "prelaunch_failure" in old and (
            key not in new_attempts
            or new_attempts[key].get("prelaunch_failure") != old["prelaunch_failure"]
        ):
            raise ValueError("prelaunch_failure is immutable checked recovery evidence")
    for key, new in new_attempts.items():
        old = old_attempts.get(key)
        if "prelaunch_failure" not in new or (old is not None and "prelaunch_failure" in old):
            continue
        executor = new.get("executor")
        if (not isinstance(executor, dict)
                or authorization != (*key, executor.get("execution_id"))
                or old is None or old.get("status") != "running"
                or new.get("status") != "interrupted"):
            raise ValueError("prelaunch_failure requires checked v7 pre-launch terminalization")


def _prelaunch_allowed_paths(
    task: dict[str, Any], attempt: dict[str, Any],
) -> tuple[dict[str, str | None], set[str]]:
    """Recognize only mutable drafts and frozen inputs inside this attempt."""
    prefix = attempt["attempt_dir"] + "/"
    files: dict[str, str | None] = {}
    directories: set[str] = set()
    agent = task["agent"]
    if agent in {"feature", "screen", "compare", "judge"}:
        files.update({prefix + name: None for name in (
            "result.preflight.json", "result.preflight.state.json",
        )})
    if agent == "report":
        files.update({prefix + name: None for name in (
            "report.preflight.md", "report.preflight.json",
        )})
    role_io = attempt.get("role_io", {})
    if not isinstance(role_io, dict):
        raise ValueError("pre-launch attempt role_io is invalid")
    if agent == "search" and attempt.get("semantic_handoff_file") is not None:
        semantic = prefix + "semantic_handoff.json"
        if (attempt["semantic_handoff_file"] != semantic
                or role_io.get("semantic_handoff_file") != semantic):
            raise ValueError("pre-launch semantic handoff differs from its registered path")
        files[semantic] = None
    for selected in attempt.get("selected_inputs", []):
        if not isinstance(selected, dict):
            raise ValueError("pre-launch selected input binding is invalid")
        path = selected.get("path")
        if isinstance(path, str) and path.startswith(prefix):
            REPLY_SECURITY.relative_parts(path)
            digest = selected.get("sha256")
            if path not in attempt["input_files"] or not isinstance(digest, str) or SHA256_RE.fullmatch(digest) is None:
                raise ValueError("pre-launch attempt-local input lacks its frozen path/hash")
            if path == attempt["output_file"]:
                raise ValueError("pre-launch official output cannot be an input")
            files[path] = digest
    # Empty registered acquisition directories do not establish a provider
    # call. Any file inside them still needs an exact frozen input binding.
    for field in ("log_dir", "web_receipt_dir"):
        path = attempt.get(field, role_io.get(field))
        if path is None:
            continue
        if not isinstance(path, str) or not path.startswith(prefix):
            raise ValueError("pre-launch acquisition directory must be attempt-local")
        REPLY_SECURITY.relative_parts(path)
        directories.add(path)
    for path in [*files, *directories]:
        parent = str(Path(path).parent)
        while parent.startswith(prefix):
            directories.add(parent)
            parent = str(Path(parent).parent)
    return files, directories


def _prelaunch_files_snapshot(
    root: Path, task: dict[str, Any], attempt: dict[str, Any],
) -> dict[str, Any]:
    """Inspect only the registered attempt, never sibling attempts or cases."""
    files, directories = _prelaunch_allowed_paths(task, attempt)
    result: dict[str, Any] = {"directories": [], "files": [], "missing_path": None}
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

    def inspect(directory_fd: int, relative: str) -> None:
        info = os.fstat(directory_fd)
        result["directories"].append((relative, info.st_dev, info.st_ino, info.st_mtime_ns))
        for name in sorted(os.listdir(directory_fd)):
            path = relative + "/" + name
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode) and path in directories:
                child = os.open(name, flags, dir_fd=directory_fd)
                try:
                    inspect(child, path)
                finally:
                    os.close(child)
                continue
            if path == attempt["output_file"]:
                raise ValueError("pre-launch terminalization requires no official result")
            if path not in files or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("pre-launch attempt contains provider/raw evidence or an unknown file: " + path)
            snapshot = REPLY_SECURITY.read_relative(root, path, "pre-launch preserved input/draft")
            if files[path] is not None and snapshot.digest != files[path]:
                raise ValueError("pre-launch frozen input hash differs from its registered value")
            result["files"].append({"path": path, "sha256": snapshot.digest, "identity": snapshot.identity})

    # Descriptor-bound traversal also permits a registration whose directory
    # creation failed before invocation. No missing parent is created here.
    with REPLY_SECURITY.open_parent(root, ".prelaunch-inspection") as (root_fd, _leaf):
        current = os.dup(root_fd)
        try:
            prefix: list[str] = []
            for part in REPLY_SECURITY.relative_parts(attempt["attempt_dir"]):
                prefix.append(part)
                try:
                    child = os.open(part, flags, dir_fd=current)
                except FileNotFoundError:
                    result["missing_path"] = "/".join(prefix)
                    return result
                os.close(current)
                current = child
            inspect(current, attempt["attempt_dir"])
        finally:
            os.close(current)
    return result


def _validate_prelaunch_v7_identity(
    state_path: Path, state: dict[str, Any], task_key: str,
    task: dict[str, Any], attempt: dict[str, Any], marker: dict[str, Any],
    execution_id: str, status: str,
    *, require_task_status: bool = True, require_unselected: bool = True,
) -> dict[str, Any]:
    if (state.get("schema_version") != 3 or state.get("contract_version") != 7
            or task.get("agent") not in WORKFLOW_V7.ROLES
            or WORKFLOW_V7._legacy_extension(task_key, task)
            or _is_reply_v1_task_key(task_key)
            or attempt.get("mode") == "proactive_amendment"
            or attempt.get("contract_version") != 7):
        raise ValueError("pre-launch terminalization only supports v7 root-review roles")
    executor = attempt.get("executor")
    if (not isinstance(executor, dict) or executor.get("mode") != "specialist"
            or executor.get("execution_id") != execution_id
            or WORKFLOW_V7.SAFE_ID.fullmatch(execution_id) is None):
        raise ValueError("pre-launch terminalization requires the exact specialist execution_id")
    if ((require_task_status and task.get("status") != status)
            or (require_unselected and task.get("selected_attempt") is not None)
            or attempt.get("status") != status or marker.get("status") != "running"
            or marker.get("task_key") != task_key or marker.get("attempt_id") != attempt.get("attempt_id")
            or marker.get("agent") != task["agent"]
            or any(marker.get(field) != attempt.get(field) for field in (
                "attempt_dir", "output_file", "input_files", "contract_version", "executor",
            ))):
        raise ValueError("pre-launch terminalization requires an exact unselected attempt and marker")
    if any(field in record for record in (attempt, marker, executor) for field in RUNTIME_BINDING_FIELDS):
        raise ValueError("pre-launch terminalization conflicts with a native runtime binding")
    used = state.get("provider_calls_used", 0)
    if type(used) is not int or used < 0:
        raise ValueError("pre-launch terminalization requires known global provider accounting")
    V7_BUDGET.unresolved_reservations(state)
    attempt_id = attempt.get("attempt_id")
    if not isinstance(attempt_id, str) or ATTEMPT_ID_RE.fullmatch(attempt_id) is None:
        raise ValueError("pre-launch attempt_id is invalid")
    expected_dir = f"attempts/{task_key.replace(':', '_')}/{attempt_id}"
    if (attempt.get("attempt_dir") != expected_dir
            or attempt.get("output_file") != expected_dir + ("/report.md" if task["agent"] == "report" else "/result.json")
            or not isinstance(attempt.get("input_files"), list)
            or not isinstance(attempt.get("selected_inputs", []), list)):
        raise ValueError("pre-launch attempt paths or inputs differ from the v7 registration")
    for record in (attempt, marker):
        if "result_sha256" in record or "execution_ended" in record:
            raise ValueError("pre-launch terminalization conflicts with recorded execution/result evidence")
        for field in ("artifact_files", "retrieval_artifacts", "paper_evidence_artifacts", "evidence_manifest"):
            if field in record and record[field] != []:
                raise ValueError("pre-launch terminalization conflicts with registered provider evidence")
        for field in ("provider_calls_used", "provider_calls_accounted", "provider_calls_unresolved", "attempts_used", "completed_substantive_rounds"):
            if field in record and (type(record[field]) is not int or record[field] != 0):
                raise ValueError("pre-launch terminalization conflicts with nonzero or unknown provider accounting")
    return _prelaunch_files_snapshot(state_path.parent, task, attempt)


def validate_prelaunch_v7_failure_proof(
    state_path: Path, state: dict[str, Any], task_key: str,
    task: dict[str, Any], attempt: dict[str, Any],
) -> dict[str, Any]:
    """Recheck the historical proof without authorizing current task actions.

    Completion may have a selected successor; retry and source closure must
    additionally enforce their current-task gates through the wrapper below.
    """
    failure = attempt.get("prelaunch_failure")
    marker = attempt.get(RECOVERY_MARKER_FIELD)
    if (not isinstance(failure, dict) or not isinstance(marker, dict)
            or failure.get("version") != 1
            or any(failure.get(field) is not True for field in (
                "runtime_not_started", "provider_calls_not_started", "coordinator_assertion",
            ))
            or not all(isinstance(failure.get(field), str) and failure[field].strip() for field in (
                "execution_id", "failure_code", "reason",
            ))
            or failure.get("running_marker_sha256") != _prelaunch_digest(marker)
            or attempt.get("failure_signature") != _prelaunch_digest(failure)):
        raise ValueError("pre-launch failure receipt/signature is invalid")
    matches = [item for item in task.get("attempts", []) if isinstance(item, dict) and item.get("attempt_id") == attempt.get("attempt_id")]
    if len(matches) != 1 or matches[0] != attempt or state.get("tasks", {}).get(task_key) != task:
        raise ValueError("pre-launch failure attempt identity is ambiguous")
    snapshot = _validate_prelaunch_v7_identity(
        state_path, state, task_key, task, attempt, marker, failure["execution_id"], "interrupted",
        require_task_status=False, require_unselected=False,
    )
    WORKFLOW_V7.validate_frozen_io(
        state_path.parent, state, attempt, require_current_selection=False,
    )
    preserved = [{"path": item["path"], "sha256": item["sha256"]} for item in snapshot["files"]]
    if failure.get("preserved_files") != preserved:
        raise ValueError("pre-launch preserved input/draft bytes changed")
    path, digest = failure.get("evidence_path"), failure.get("evidence_sha256")
    if (path is None) != (digest is None):
        raise ValueError("pre-launch evidence path/hash must be paired")
    if path is not None:
        if REPLY_SECURITY.read_relative(state_path.parent, path, "pre-launch failure evidence").digest != digest:
            raise ValueError("pre-launch failure evidence hash mismatch")
    return failure


def validate_prelaunch_v7_failure(
    state_path: Path, state: dict[str, Any], task_key: str,
    task: dict[str, Any], attempt: dict[str, Any],
) -> dict[str, Any]:
    """Recheck proof and current-task eligibility for retry or source closure."""
    if task.get("selected_attempt") is not None:
        raise ValueError("pre-launch recovery requires an unselected task")
    if (task.get("status") == "running"
            or any(isinstance(item, dict) and item.get("status") == "running" for item in task.get("attempts", []))
            or any(isinstance(item, dict) and item.get("task_key") == task_key for item in state.get("running_tasks", []))):
        raise ValueError("pre-launch failure task still has a running attempt or marker")
    return validate_prelaunch_v7_failure_proof(state_path, state, task_key, task, attempt)


def end_prelaunch_v7_execution(
    state_path: Path, expected_revision: int, task_key: str, attempt_id: str,
    execution_id: str, failure_code: str, reason: str, *,
    runtime_not_started: bool, provider_calls_not_started: bool,
    evidence_path: str | None = None, evidence_sha256: str | None = None,
) -> int:
    """Interrupt one registration after the coordinator confirms no invocation.

    This helper verifies persisted state and files, not the native runtime
    service. The coordinator must first establish that no execution was created.
    """
    if not all(isinstance(item, str) and item.strip() for item in (
        task_key, attempt_id, execution_id, failure_code, reason,
    )):
        raise ValueError("pre-launch ending requires identity, execution_id, failure_code, and reason")
    if runtime_not_started is not True or provider_calls_not_started is not True:
        raise ValueError("pre-launch ending requires explicit no-runtime/no-provider assertions")
    if (evidence_path is None) != (evidence_sha256 is None):
        raise ValueError("pre-launch evidence path and SHA-256 must be paired")
    if evidence_sha256 is not None and (not isinstance(evidence_sha256, str) or SHA256_RE.fullmatch(evidence_sha256) is None):
        raise ValueError("pre-launch evidence SHA-256 is invalid")
    checked: dict[str, Any] = {}

    def build(state: dict[str, Any]) -> list[dict[str, Any]]:
        task = state.get("tasks", {}).get(task_key)
        attempts = task.get("attempts") if isinstance(task, dict) else None
        running = state.get("running_tasks")
        if not isinstance(attempts, list) or not isinstance(running, list):
            raise ValueError("pre-launch ending requires registered tasks/running_tasks")
        matches = [(index, item) for index, item in enumerate(attempts) if isinstance(item, dict) and item.get("attempt_id") == attempt_id]
        markers = [(index, item) for index, item in enumerate(running) if isinstance(item, dict) and item.get("task_key") == task_key]
        if len(matches) != 1 or len(markers) != 1:
            raise ValueError("pre-launch ending requires one exact attempt and running marker")
        index, attempt = matches[0]
        marker_index, marker = markers[0]
        if any(field in attempt for field in (RECOVERY_MARKER_FIELD, "prelaunch_failure", "failure_signature")):
            raise ValueError("pre-launch attempt already has recovery/failure evidence")
        validate_runtime_binding_transition(state, state)
        problems = WORKFLOW_V7.validate_state(state)
        if problems:
            raise ValueError("v7 state invalid: " + "; ".join(problems))
        snapshot = _validate_prelaunch_v7_identity(
            state_path, state, task_key, task, attempt, marker, execution_id, "running",
        )
        evidence = None
        if evidence_path is not None:
            if not isinstance(evidence_path, str) or evidence_path.startswith(attempt["attempt_dir"] + "/"):
                raise ValueError("pre-launch failure evidence must be outside the registered attempt")
            evidence = REPLY_SECURITY.read_relative(state_path.parent, evidence_path, "pre-launch failure evidence")
            if evidence.digest != evidence_sha256:
                raise ValueError("pre-launch failure evidence hash mismatch")
        failure = {
            "version": 1, "execution_id": execution_id,
            "failure_code": failure_code.strip(), "reason": reason.strip(),
            "runtime_not_started": True, "provider_calls_not_started": True,
            "coordinator_assertion": True, "running_marker_sha256": _prelaunch_digest(marker),
            "preserved_files": [{"path": item["path"], "sha256": item["sha256"]} for item in snapshot["files"]],
            **({"evidence_path": evidence_path, "evidence_sha256": evidence.digest} if evidence is not None else {}),
        }
        signature = _prelaunch_digest(failure)
        checked.update(task=task, attempt=attempt, snapshot=snapshot, evidence=evidence)
        token = json_pointer_token(task_key)
        base = f"/tasks/{token}/attempts/{index}"
        operations = [
            {"op": "replace", "path": f"/tasks/{token}/status", "value": "interrupted"},
            {"op": "replace", "path": base + "/status", "value": "interrupted"},
            {"op": "add", "path": base + "/prelaunch_failure", "value": failure},
            {"op": "add", "path": base + "/failure_signature", "value": signature},
            {"op": "add", "path": base + "/" + RECOVERY_MARKER_FIELD, "value": json.loads(json.dumps(marker))},
            {"op": "remove", "path": f"/running_tasks/{marker_index}"},
            {"op": "add", "path": "/coordination/decisions/-", "value": {
                "kind": "end_prelaunch_execution", "task_key": task_key,
                "attempt_id": attempt_id, "execution_id": execution_id,
                "terminal_status": "interrupted", "failure_signature": signature,
                "failure_code": failure_code.strip(), "reason": reason.strip(),
                "runtime_not_started": True, "provider_calls_not_started": True,
            }},
        ]
        operations.extend(_v7_terminal_business_operations(
            state_path, state, task_key, task, attempt, index, "interrupted",
            official_data=None, validated_failure=None, failure_validated=False,
            no_provider_call_started=True,
        ))
        return operations

    def unchanged() -> None:
        if _prelaunch_files_snapshot(state_path.parent, checked["task"], checked["attempt"]) != checked["snapshot"]:
            raise ValueError("pre-launch attempt files changed during terminalization")
        if checked["evidence"] is not None:
            REPLY_SECURITY.verify(checked["evidence"], "pre-launch failure evidence")

    return _update_state(
        state_path, expected_revision, build, before_replace=unchanged,
        _allow_unbound_prelaunch_interrupt=(task_key, attempt_id, "interrupted"),
        _allow_v7_prelaunch_terminalization=(task_key, attempt_id, execution_id),
    )


def terminalize_runtime_task(
    state_path: Path,
    expected_revision: int,
    task_key: str,
    attempt_id: str,
    runtime_task_id: str,
    runtime_generation: int,
    terminal_status: str,
    allow_existing_invalid_output: bool = False,
    validate_failed_result: Callable[[dict[str, Any], dict[str, Any], dict[str, Any], bytes], dict[str, Any] | None] | None = None,
) -> int:
    """Explicitly terminalize one exact bound runtime after verified termination."""
    if not all(isinstance(value, str) and value for value in (task_key, attempt_id, runtime_task_id)):
        raise ValueError("runtime terminalization identity must use non-empty strings")
    if type(runtime_generation) is not int or runtime_generation < 1:
        raise ValueError("runtime_generation must be a positive integer")
    if terminal_status not in {"failed", "interrupted"}:
        raise ValueError("terminal_status must be failed or interrupted")
    if allow_existing_invalid_output and terminal_status != "failed":
        raise ValueError("existing output may only be terminalized as failed")
    authorization = (
        task_key, attempt_id, runtime_task_id, runtime_generation, terminal_status,
    )

    def build_operations(state: dict[str, Any]) -> object:
        tasks = state.get("tasks")
        running = state.get("running_tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) else None
        if not isinstance(task, dict) or not isinstance(running, list):
            raise ValueError("state tasks/running_tasks are invalid")
        if task.get("status") != "running" or task.get("selected_attempt") is not None:
            raise ValueError("runtime terminalization requires one unselected running task")
        attempts = task.get("attempts")
        attempt_matches = [
            (index, attempt)
            for index, attempt in enumerate(attempts if isinstance(attempts, list) else [])
            if isinstance(attempt, dict) and attempt.get("attempt_id") == attempt_id
        ]
        marker_matches = [
            (index, marker)
            for index, marker in enumerate(running)
            if isinstance(marker, dict) and marker.get("task_key") == task_key
        ]
        if len(attempt_matches) != 1 or len(marker_matches) != 1:
            raise ValueError("runtime terminalization requires one exact attempt and marker")
        attempt_index, attempt = attempt_matches[0]
        marker_index, marker = marker_matches[0]
        if (
            marker.get("attempt_id") != attempt_id
            or attempt.get("status") != "running"
            or marker.get("status") != "running"
            or marker.get("agent") != task.get("agent")
            or any(
                marker.get(field) != attempt.get(field)
                for field in ("attempt_dir", "output_file", "input_files")
            )
            or _runtime_binding(attempt, "runtime terminalization attempt")
            != (runtime_task_id, runtime_generation)
            or _runtime_binding(marker, "runtime terminalization marker")
            != (runtime_task_id, runtime_generation)
        ):
            raise ValueError("runtime terminalization identity does not exactly match")
        if RECOVERY_MARKER_FIELD in attempt:
            raise ValueError("runtime terminalization attempt already has a recovery marker")
        output_file = attempt.get("output_file")
        fetch_output_snapshot = None
        fetch_validation_rejection = None
        web_search_output_snapshot = None
        v7_verified_snapshot = None
        v7_failure_info = None
        try:
            REPLY_SECURITY.validate_root_selected_attempt(
                state_path.parent,
                task_key,
                attempt_id,
                attempt.get("attempt_dir"),
                output_file,
                label="runtime terminalization",
            )
            REPLY_SECURITY.make_directory(
                state_path.parent,
                attempt.get("attempt_dir"),
                exist_ok=True,
            )
            with REPLY_SECURITY.open_parent(
                state_path.parent, output_file, create=False
            ) as (parent_fd, leaf):
                try:
                    os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    if (attempt.get("contract_version") == 7 and terminal_status == "failed"
                            and callable(validate_failed_result)):
                        before = REPLY_SECURITY.read_relative(
                            state_path.parent, output_file, "v7 specialist failure result"
                        )
                        v7_failure_info = validate_failed_result(state, task, attempt, before.data)
                        after = REPLY_SECURITY.read_relative(
                            state_path.parent, output_file, "v7 specialist failure result"
                        )
                        if before.digest != after.digest:
                            raise ValueError("v7 specialist failure result changed during validation")
                        v7_verified_snapshot = before
                    screen_output_valid = (
                        task.get("agent") == "screen"
                        and _screen_output_has_preflight_queue_pointer(
                            state_path.parent,
                            task_key,
                            attempt_id,
                            attempt,
                        )
                    )
                    paper_output_valid = (
                        task.get("agent") == "paper"
                        and _paper_output_is_terminal_failure(
                            state_path.parent,
                            task_key,
                            attempt_id,
                            attempt,
                        )
                    )
                    report_output_invalid = (
                        allow_existing_invalid_output
                        and _report_output_is_invalid_draft(
                            state_path.parent,
                            task_key,
                            attempt_id,
                            task,
                            attempt,
                            state,
                        )
                    )
                    if task.get("agent") == "fetch":
                        fetch_output_snapshot = _fetch_output_web_history_service_failure_snapshot(
                            state_path.parent,
                            task_key,
                            attempt_id,
                            attempt,
                            task,
                        )
                        if fetch_output_snapshot is None and allow_existing_invalid_output:
                            web_fetch_failure = _fetch_output_web_failure_snapshot(
                                state_path.parent, task_key, attempt_id, task, attempt, state,
                            )
                            if web_fetch_failure is not None:
                                fetch_output_snapshot, fetch_validation_rejection = web_fetch_failure
                            else:
                                if task.get("mode") == "paper_doi":
                                    fetch_output_snapshot = _fetch_output_paper_failure_snapshot(
                                        state_path.parent,
                                        state,
                                        task_key,
                                        attempt_id,
                                        task,
                                        attempt,
                                    )
                                else:
                                    fetch_output_snapshot = _fetch_output_patent_failure_snapshot(
                                        state_path.parent, task_key, attempt_id, task, attempt, state,
                                    )
                    if allow_existing_invalid_output and task.get("agent") == "search":
                        web_search_output_snapshot = _web_search_output_service_failure_snapshot(
                            state_path.parent, task_key, attempt_id, task, attempt, state,
                        )
                    if not (
                        v7_verified_snapshot is not None or (allow_existing_invalid_output
                        and (
                            screen_output_valid
                            or paper_output_valid
                            or report_output_invalid
                            or fetch_output_snapshot is not None
                            or web_search_output_snapshot is not None
                        ))
                    ):
                        raise ValueError(
                            "runtime terminalization requires output_file to be absent"
                        )
                    preserved_output_snapshot = v7_verified_snapshot or fetch_output_snapshot or web_search_output_snapshot
                    if preserved_output_snapshot is not None:
                        registered_hash = attempt.get("result_sha256")
                        if registered_hash is not None and registered_hash != preserved_output_snapshot.digest:
                            label = "WebSearch" if web_search_output_snapshot is not None else "Fetch"
                            raise ValueError(
                                f"{label} failure output SHA-256 does not match state"
                            )
        except REPLY_SECURITY.SecurityError as exc:
            raise ValueError("runtime terminalization output_file is invalid") from exc
        task_token = json_pointer_token(task_key)
        operations = []
        preserved_output_snapshot = v7_verified_snapshot or fetch_output_snapshot or web_search_output_snapshot
        if preserved_output_snapshot is not None and attempt.get("result_sha256") is None:
            operations.append({
                "op": "add",
                "path": f"/tasks/{task_token}/attempts/{attempt_index}/result_sha256",
                "value": preserved_output_snapshot.digest,
            })
        if fetch_validation_rejection is not None:
            operations.append({
                "op": "add",
                "path": f"/tasks/{task_token}/attempts/{attempt_index}/{FETCH_VALIDATION_REJECTION_FIELD}",
                "value": json.loads(json.dumps(fetch_validation_rejection, ensure_ascii=False)),
            })
        if attempt.get("contract_version") == 7 and terminal_status == "failed":
            failure_value = {
                "status": terminal_status,
                "result_sha256": preserved_output_snapshot.digest if preserved_output_snapshot is not None else None,
                "validation_rejection": fetch_validation_rejection,
            }
            operations.append({
                "op": "add",
                "path": f"/tasks/{task_token}/attempts/{attempt_index}/failure_signature",
                "value": hashlib.sha256(json.dumps(failure_value, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest(),
            })
        operations.extend([
            {"op": "replace", "path": f"/tasks/{task_token}/status", "value": terminal_status},
            {
                "op": "replace",
                "path": f"/tasks/{task_token}/attempts/{attempt_index}/status",
                "value": terminal_status,
            },
            {
                "op": "add",
                "path": f"/tasks/{task_token}/attempts/{attempt_index}/{RECOVERY_MARKER_FIELD}",
                "value": json.loads(json.dumps(marker, ensure_ascii=False)),
            },
            {"op": "remove", "path": f"/running_tasks/{marker_index}"},
        ])
        if attempt.get("contract_version") == 7:
            operations.append({
                "op": "add",
                "path": f"/tasks/{task_token}/attempts/{attempt_index}/execution_ended",
                "value": {
                    "status": "stopped" if terminal_status == "failed" else "cancelled",
                    "evidence": "explicit_runtime_terminalization",
                    "runtime_task_id": runtime_task_id,
                    "runtime_generation": runtime_generation,
                },
            })
        if attempt.get("contract_version") == 7:
            operations.extend(_v7_terminal_business_operations(
                state_path, state, task_key, task, attempt, attempt_index, terminal_status,
                official_data=v7_verified_snapshot.data if v7_verified_snapshot is not None else None,
                validated_failure=v7_failure_info,
                failure_validated=v7_verified_snapshot is not None,
            ))
        return operations

    return _update_state(
        state_path,
        expected_revision,
        build_operations,
        _allow_runtime_terminalization=authorization,
    )


def reject_paper_provenance(
    state_path: Path,
    expected_revision: int,
    task_key: str,
    attempt_id: str,
    runtime_task_id: str,
    runtime_generation: int,
    expected_result_sha256: str,
    native_session: str,
    expected_native_sha256: str,
) -> int:
    """Atomically reject one old-ledger Paper result after native proof.

    This is intentionally separate from ``terminalize_runtime_task``.  The
    latter keeps its historical output whitelist; this mode has its own
    Paper-only proof and never accepts a caller-supplied failure reason.
    """
    authorization = (
        task_key, attempt_id, runtime_task_id, runtime_generation, "failed",
    )

    def build_operations(state: dict[str, Any]) -> object:
        tasks = state.get("tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) else None
        if not isinstance(task, dict):
            raise ValueError("Paper provenance rejection requires an exact task")
        attempts = task.get("attempts")
        matches = [
            (index, item)
            for index, item in enumerate(attempts if isinstance(attempts, list) else [])
            if isinstance(item, dict) and item.get("attempt_id") == attempt_id
        ]
        running = state.get("running_tasks")
        marker_matches = [
            (index, item)
            for index, item in enumerate(running if isinstance(running, list) else [])
            if isinstance(item, dict)
            and item.get("task_key") == task_key
            and item.get("attempt_id") == attempt_id
        ]
        if len(matches) != 1 or len(marker_matches) != 1:
            raise ValueError("Paper provenance rejection requires one exact attempt and marker")
        attempt_index, attempt = matches[0]
        marker_index, marker = marker_matches[0]
        if RECOVERY_MARKER_FIELD in attempt:
            raise ValueError("Paper provenance rejection attempt already has a recovery marker")
        if "paper_provenance_rejection" in attempt:
            raise ValueError("Paper provenance rejection metadata already exists")
        evidence = PAPER_PROVENANCE.verify_paper_provenance(
            state_root=state_path.parent,
            state=state,
            task_key=task_key,
            attempt_id=attempt_id,
            runtime_task_id=runtime_task_id,
            runtime_generation=runtime_generation,
            expected_result_sha256=expected_result_sha256,
            native_session=native_session,
            expected_native_sha256=expected_native_sha256,
        )
        task_token = json_pointer_token(task_key)
        attempt_path = f"/tasks/{task_token}/attempts/{attempt_index}"
        selected_path = f"/tasks/{task_token}/selected_attempt"
        selected_operation = "replace" if "selected_attempt" in task else "add"
        operations: list[dict[str, Any]] = [
            {"op": "replace", "path": f"/tasks/{task_token}/status", "value": "failed"},
            {"op": "replace", "path": f"{attempt_path}/status", "value": "failed"},
            {"op": "add", "path": f"{attempt_path}/{RECOVERY_MARKER_FIELD}", "value": json.loads(json.dumps(marker, ensure_ascii=False))},
            {"op": "add", "path": f"{attempt_path}/paper_provenance_rejection", "value": evidence},
            {"op": selected_operation, "path": selected_path, "value": None},
            {"op": "remove", "path": f"/running_tasks/{marker_index}"},
        ]
        return operations

    return _update_state(
        state_path,
        expected_revision,
        build_operations,
        _allow_runtime_terminalization=authorization,
    )


def _path_overlaps(path: str, protected: str) -> bool:
    return (
        path == protected
        or path.startswith(protected + "/")
        or protected.startswith(path + "/")
    )


def _is_reply_v1_task_key(value: object) -> bool:
    return isinstance(value, str) and REPLY_V1_TASK_KEY_RE.fullmatch(value) is not None


def _is_reply_v1_marker(value: object) -> bool:
    return isinstance(value, dict) and _is_reply_v1_task_key(value.get("task_key"))


def _root_selection_snapshot_operations(
    state_path: Path,
    state: dict[str, Any],
    operations: object,
    *,
    created: list[Path] | None = None,
) -> list[dict[str, Any]]:
    """Bind selected root feature/compare/judge bytes in the generic writer."""
    if not isinstance(operations, list):
        return []
    projected = json.loads(json.dumps(state))
    apply_operations(projected, operations)
    tasks = projected.get("tasks") if isinstance(projected.get("tasks"), dict) else {}
    root = state_path.parent
    pending: dict[Path, object] = {}
    extra: list[dict[str, Any]] = []
    bound_paths: set[str] = set()
    for operation in operations:
        if not isinstance(operation, dict) or operation.get("op") not in {"add", "replace"}:
            continue
        pointer = operation.get("path")
        if not isinstance(pointer, str):
            continue
        try:
            parts = pointer_parts(pointer)
        except ValueError:
            continue
        if len(parts) != 3 or parts[0] != "tasks" or parts[2] != "selected_attempt":
            continue
        task_key = parts[1]
        if _is_reply_v1_task_key(task_key):
            continue
        task = tasks.get(task_key)
        if (
            not isinstance(task, dict)
            or task.get("reply_round_id") is not None
            or task.get("agent") not in {"feature", "compare", "judge"}
        ):
            continue
        attempt_id = operation.get("value")
        if not isinstance(attempt_id, str) or not attempt_id:
            continue
        attempts = task.get("attempts")
        matches = [
            (index, attempt)
            for index, attempt in enumerate(attempts if isinstance(attempts, list) else [])
            if isinstance(attempt, dict) and attempt.get("attempt_id") == attempt_id
        ]
        if len(matches) != 1:
            raise ValueError(f"root selection {task_key!r}: selected attempt is not unique")
        index, attempt = matches[0]
        if attempt.get("status") not in {"completed", "late_completed"}:
            raise ValueError(f"root selection {task_key!r}: selected attempt is incomplete")
        original_task = state.get("tasks", {}).get(task_key) if isinstance(state.get("tasks"), dict) else None
        original_attempts = original_task.get("attempts") if isinstance(original_task, dict) else None
        original_matches = [
            candidate for candidate in original_attempts
            if isinstance(candidate, dict) and candidate.get("attempt_id") == attempt_id
        ] if isinstance(original_attempts, list) else []
        if len(original_matches) == 1 and original_matches[0].get("status") in {"failed", "interrupted"}:
            raise ValueError(
                f"root selection {task_key!r}: failed/interrupted attempts are immutable; create a new attempt"
            )
        output_file = attempt.get("output_file")
        expected_hash = attempt.get("result_sha256")
        if not isinstance(output_file, str) or not output_file:
            raise ValueError(f"root selection {task_key!r}: output_file is required")
        if not isinstance(expected_hash, str) or SHA256_RE.fullmatch(expected_hash) is None:
            raise ValueError(f"root selection {task_key!r}: result_sha256 is required")
        try:
            REPLY_SECURITY.validate_root_selected_attempt(
                root,
                task_key,
                attempt_id,
                attempt.get("attempt_dir"),
                output_file,
                label=f"root selection {task_key}",
            )
            snapshot = REPLY_SECURITY.read_relative(root, output_file, f"root selection {task_key}")
        except REPLY_SECURITY.SecurityError as exc:
            raise ValueError(f"root selection {task_key!r}: result is not safely readable") from exc
        if snapshot.digest != expected_hash:
            raise ValueError(f"root selection {task_key!r}: result SHA-256 mismatch")
        try:
            payload = REPLY_SECURITY.parse_json(snapshot, f"root selection {task_key}")
        except REPLY_SECURITY.SecurityError as exc:
            raise ValueError(f"root selection {task_key!r}: result is not valid JSON") from exc
        try:
            REPLY_SECURITY.validate_root_selected_attempt(
                root,
                task_key,
                attempt_id,
                attempt.get("attempt_dir"),
                output_file,
                payload=payload,
                label=f"root selection {task_key}",
            )
        except REPLY_SECURITY.SecurityError as exc:
            raise ValueError(f"root selection {task_key!r}: result identity/path mismatch") from exc
        manual_accept = user_accepted_attempt_copy_requested(attempt)
        if task.get("agent") == "feature" and task.get("reply_round_id") is None and not manual_accept:
            validator_spec = importlib.util.spec_from_file_location(
                "workflow_feature_candidate_validator", ROOT / "scripts" / "validate_workflow_contract.py"
            )
            assert validator_spec and validator_spec.loader
            validator = importlib.util.module_from_spec(validator_spec)
            validator_spec.loader.exec_module(validator)
            feature_errors: list[str] = []
            task_info_path = root / "task_info.json"
            claim_task_info = (
                validator.load_json(task_info_path, feature_errors)
                if payload.get("retrieval_contract_version") == 3
                else None
            )
            validator.validate_feature_result(
                snapshot.path,
                payload,
                feature_errors,
                claim_task_info,
                task_info_path if payload.get("retrieval_contract_version") == 3 else None,
            )
            # Feature validation keeps producer-label advisories in its
            # historical list[str] API.  Root selection is governed by the
            # machine-readable receipt contract, where those advisories are
            # warnings (and only hard diagnostics block selection).
            hard_feature_errors = [
                message
                for message in feature_errors
                if validator._receipt_severity(message) == "hard"
            ]
            if hard_feature_errors:
                raise ValueError(
                    f"root selection {task_key!r}: Feature candidate failed validation: {hard_feature_errors[0]}"
                )
        destination = REPLY_SECURITY.snapshot_path(root, snapshot)
        relative_snapshot = str(destination.relative_to(root))
        existing = attempt.get("result_snapshot_file")
        if existing is not None:
            if existing != relative_snapshot:
                raise ValueError(f"root selection {task_key!r}: result_snapshot_file is not content-addressed")
            try:
                bound = REPLY_SECURITY.read_relative(root, existing, f"root selection {task_key} snapshot")
            except REPLY_SECURITY.SecurityError as exc:
                raise ValueError(f"root selection {task_key!r}: result snapshot is unreadable") from exc
            if bound.digest != expected_hash or bound.data != snapshot.data:
                raise ValueError(f"root selection {task_key!r}: result snapshot binding changed")
            continue
        raw_task_token = pointer[1:].split("/", 2)[1]
        attempt_pointer = f"/tasks/{raw_task_token}/attempts/{index}/result_snapshot_file"
        if attempt_pointer in bound_paths:
            continue
        bound_paths.add(attempt_pointer)
        pending.setdefault(snapshot.path, snapshot)
        extra.append({"op": "add", "path": attempt_pointer, "value": relative_snapshot})
    if pending:
        _bindings, created_paths = REPLY_SECURITY.materialize(
            root, tuple(pending.values()), "root selected result snapshot"
        )
        if created is not None:
            created.extend(created_paths)
    return extra


def _validate_fetch_selection_projection(
    state_path: Path,
    previous_state: dict[str, Any],
    projected_state: dict[str, Any],
) -> None:
    """Reject a new Fetch selected pointer unless its result is successful.

    The full workflow validator performs the same semantic gate after a
    state has been written.  The generic JSON-patch path must enforce the
    narrow selection invariant while the transaction is still locked so a
    partial archive result cannot be published as selected first.
    """
    previous_tasks = previous_state.get("tasks") if isinstance(previous_state.get("tasks"), dict) else {}
    projected_tasks = projected_state.get("tasks") if isinstance(projected_state.get("tasks"), dict) else {}
    root = state_path.parent
    for task_key, task in projected_tasks.items():
        if not isinstance(task_key, str) or not isinstance(task, dict) or task.get("agent") != "fetch":
            continue
        selected = task.get("selected_attempt")
        previous_task = previous_tasks.get(task_key) if isinstance(previous_tasks, dict) else None
        previous_selected = previous_task.get("selected_attempt") if isinstance(previous_task, dict) else None
        if selected is None or selected == previous_selected:
            continue
        if not isinstance(selected, str) or not selected:
            raise ValueError(f"Fetch selection {task_key!r}: selected attempt must be a non-empty string")
        attempts = task.get("attempts")
        matches = [
            (index, attempt)
            for index, attempt in enumerate(attempts if isinstance(attempts, list) else [])
            if isinstance(attempt, dict) and attempt.get("attempt_id") == selected
        ]
        if len(matches) != 1:
            raise ValueError(f"Fetch selection {task_key!r}: selected attempt is not unique")
        _index, attempt = matches[0]
        if attempt.get("status") not in {"completed", "late_completed"}:
            raise ValueError(f"Fetch selection {task_key!r}: selected attempt is incomplete")
        output_file = attempt.get("output_file")
        try:
            REPLY_SECURITY.validate_root_selected_attempt(
                root,
                task_key,
                selected,
                attempt.get("attempt_dir"),
                output_file,
                label=f"Fetch selection {task_key}",
            )
            snapshot = REPLY_SECURITY.read_relative(root, output_file, f"Fetch selection {task_key}")
            payload = REPLY_SECURITY.parse_json(snapshot, f"Fetch selection {task_key}")
            REPLY_SECURITY.validate_root_selected_attempt(
                root,
                task_key,
                selected,
                attempt.get("attempt_dir"),
                output_file,
                payload=payload,
                label=f"Fetch selection {task_key}",
            )
        except REPLY_SECURITY.SecurityError as exc:
            raise ValueError(f"Fetch selection {task_key!r}: result is not safely readable") from exc
        expected_hash = attempt.get("result_sha256")
        if expected_hash is not None and snapshot.digest != expected_hash:
            raise ValueError(f"Fetch selection {task_key!r}: result SHA-256 mismatch")
        if payload.get("status") != "success":
            raise ValueError(f"Fetch selection {task_key!r}: selected result status must be success")


def _running_marker_is_protected(
    pointer: str,
    operation: dict[str, Any],
    state: dict[str, Any] | None,
) -> bool:
    try:
        parts = pointer_parts(pointer)
    except ValueError:
        return False
    if not parts or parts[0] != "running_tasks":
        return False
    running = state.get("running_tasks") if isinstance(state, dict) else None
    if isinstance(running, list) and any(_is_reply_v1_marker(item) for item in running):
        return True

    value = operation.get("value")
    if operation.get("op") in {"add", "replace"}:
        if len(parts) == 1 and isinstance(value, list):
            return any(_is_reply_v1_marker(item) for item in value)
        if len(parts) == 2 and _is_reply_v1_marker(value):
            return True
        if len(parts) == 3 and parts[2] == "task_key" and _is_reply_v1_task_key(value):
            return True
    return False


def _reply_task_operation_is_protected(pointer: str) -> bool:
    if not pointer.startswith("/") or pointer == "/":
        return False
    parts = pointer[1:].split("/")
    if len(parts) < 2 or parts[0] != "tasks":
        return False
    task_key = parts[1].replace("~1", ":")
    if not _is_reply_v1_task_key(task_key):
        return False
    if len(parts) == 2:
        return True
    if parts[2] != "attempts":
        return True
    if len(parts) == 3:
        return True
    attempt_index = parts[3]
    if not re.fullmatch(r"(?:0|[1-9]\d*)", attempt_index):
        return True
    if len(parts) == 4:
        return True
    field = parts[4]
    if field not in REPLY_ATTEMPT_METADATA_FIELDS:
        return True
    return field == "result_sha256" or len(parts) != 5


def _reply_round_identity_operation_is_protected(
    pointer: str, state: dict[str, Any] | None,
) -> bool:
    try:
        parts = pointer_parts(pointer)
    except ValueError:
        return False
    if len(parts) < 3 or parts[0] != "reply_rounds" or not REPLY_ROUND_ROOT_RE.fullmatch(
        f"/{parts[0]}/{parts[1]}"
    ):
        return False
    # Identity fields belong to their checked lifecycle helpers.  A generic
    # CLI patch must not add, replace, remove, or descend into one of them;
    # ``update_state_checked`` deliberately bypasses this CLI-only guard so a
    # builder can perform the first atomic registration.
    return parts[2] in REPLY_ROUND_IDENTITY_FIELDS


def _reply_result_hash_operation_is_allowed(
    pointer: str, operation: dict[str, Any], state: dict[str, Any] | None,
) -> bool:
    if not isinstance(state, dict) or operation.get("op") != "add":
        return False
    try:
        pointer_parts(pointer)
    except ValueError:
        return False
    raw_parts = pointer[1:].split("/") if pointer.startswith("/") else []
    if len(raw_parts) != 5 or raw_parts[0] != "tasks" or raw_parts[2] != "attempts" or raw_parts[4] != "result_sha256":
        return False
    task_key = raw_parts[1].replace("~1", ":").replace("~0", "~")
    if not _is_reply_v1_task_key(task_key) or not re.fullmatch(r"(?:0|[1-9]\d*)", raw_parts[3]):
        return False
    value = operation.get("value")
    if not isinstance(value, str) or SHA256_RE.fullmatch(value) is None:
        return False
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    if (
        not isinstance(task, dict)
        or task.get("status") != "running"
        or task.get("selected_attempt") is not None
    ):
        return False
    attempts = task.get("attempts")
    index = int(raw_parts[3])
    if not isinstance(attempts, list) or index >= len(attempts):
        return False
    attempt = attempts[index]
    if (
        not isinstance(attempt, dict)
        or attempt.get("status") != "running"
        or "result_sha256" in attempt
        or any(
            other_index != index
            and isinstance(other, dict)
            and other.get("status") == "running"
            for other_index, other in enumerate(attempts)
        )
    ):
        return False
    identity_fields = ("attempt_id", "attempt_dir", "output_file")
    if (
        not isinstance(task.get("agent"), str)
        or not task.get("agent")
        or not all(isinstance(attempt.get(field), str) and attempt.get(field) for field in identity_fields)
        or not isinstance(attempt.get("input_files"), list)
    ):
        return False
    running = state.get("running_tasks")
    markers = [
        item for item in running
        if isinstance(item, dict) and item.get("task_key") == task_key
    ] if isinstance(running, list) else []
    if len(markers) != 1:
        return False
    marker = markers[0]
    return (
        marker.get("attempt_id") == attempt.get("attempt_id")
        and marker.get("agent") == task.get("agent")
        and marker.get("attempt_dir") == attempt.get("attempt_dir")
        and marker.get("output_file") == attempt.get("output_file")
        and marker.get("input_files") == attempt.get("input_files")
        and isinstance(marker.get("input_files"), list)
        and marker.get("status") == "running"
    )


def reject_cli_reply_selection_operations(operations: object, state: dict[str, Any] | None = None) -> None:
    """Reserve Reply V1 selection transitions for the checked candidate helper.

    The generic CLI remains useful for ordinary workflow patches.  Reply V1
    attempt metadata is reserved for checked lifecycle helpers, except for
    first registration of a running attempt's result hash.  It cannot change
    any Reply V1 task identity/lifecycle, selected pointer, or terminal status.
    """
    if not isinstance(operations, list):
        return
    registered_result_hash_paths: set[tuple[str, ...]] = set()
    for operation in operations:
        if not isinstance(operation, dict):
            continue
        pointer = operation.get("path")
        if not isinstance(pointer, str):
            continue
        if _running_marker_is_protected(pointer, operation, state):
            raise ValueError("Reply V1 running marker is reserved for validate_reply_candidate --apply")
        if pointer == "/tasks":
            raise ValueError("Reply V1 task selection/status is reserved for validate_reply_candidate --apply")
        if pointer == "/reply_rounds":
            # Older state files may omit this optional container entirely.
            # Permit its one-time atomic creation with only initial rounds;
            # later lifecycle transitions remain reserved below.
            value = operation.get("value")
            if (
                isinstance(state, dict)
                and "reply_rounds" in state
            ) or (
                operation.get("op") != "add"
                or not isinstance(value, dict)
                or not value
                or any(
                    not isinstance(round_id, str)
                    or REPLY_ROUND_ROOT_RE.fullmatch(f"/reply_rounds/{round_id}") is None
                    or not isinstance(round_state, dict)
                    or round_state.get("status") not in REPLY_ROUND_INITIAL_STATUSES
                    or any(field in round_state for field in REPLY_ROUND_IDENTITY_FIELDS)
                    or any(field in round_state for field in REPLY_ROUND_SELECTED_POINTERS)
                    for round_id, round_state in value.items()
                )
            ):
                raise ValueError("Reply V1 selection/status is reserved for validate_reply_candidate --apply")
            continue
        if _reply_round_identity_operation_is_protected(pointer, state):
            raise ValueError("Reply V1 round identity is immutable and reserved for dedicated lifecycle helpers")
        if _reply_task_operation_is_protected(pointer):
            if _reply_result_hash_operation_is_allowed(pointer, operation, state):
                canonical_path = tuple(pointer_parts(pointer))
                if canonical_path in registered_result_hash_paths:
                    raise ValueError("Reply V1 result_sha256 may be registered only once per transaction")
                registered_result_hash_paths.add(canonical_path)
                continue
            raise ValueError(
                "Reply V1 task identity/selection is reserved for validate_reply_candidate --apply; "
                "metadata requires checked lifecycle helpers"
            )

        parts = pointer.split("/")
        if len(parts) >= 3:
            task_root = "/".join(parts[:3])
            if REPLY_STAGE_TASK_ROOT_RE.fullmatch(task_root):
                if pointer == task_root:
                    raise ValueError("Reply V1 task selection/status is reserved for validate_reply_candidate --apply")
                if len(parts) >= 4 and parts[3] in {"selected_attempt", "status"}:
                    raise ValueError("Reply V1 task selection/status is reserved for validate_reply_candidate --apply")
                if len(parts) >= 4 and parts[3] == "attempts" and (
                    len(parts) == 4
                    or (len(parts) == 5 and re.fullmatch(r"(?:\d+|-)", parts[4]))
                    or (
                        len(parts) >= 6
                        and re.fullmatch(r"(?:\d+|-)", parts[4])
                        and parts[5] == "status"
                    )
                ):
                    raise ValueError("Reply V1 task selection/status is reserved for validate_reply_candidate --apply")

            round_root = "/".join(parts[:3])
            if REPLY_ROUND_ROOT_RE.fullmatch(round_root):
                round_id = parts[2]
                rounds = state.get("reply_rounds") if isinstance(state, dict) else None
                round_state = rounds.get(round_id) if isinstance(rounds, dict) else None
                if pointer == round_root:
                    if isinstance(round_state, dict):
                        raise ValueError("Reply V1 selected pointer is reserved for validate_reply_candidate --apply")
                    value = operation.get("value")
                    if (
                        operation.get("op") != "add"
                        or not isinstance(value, dict)
                        or value.get("status") not in REPLY_ROUND_INITIAL_STATUSES
                        or any(field in value for field in REPLY_ROUND_IDENTITY_FIELDS)
                        or any(field in value for field in REPLY_ROUND_SELECTED_POINTERS)
                    ):
                        raise ValueError("Reply V1 selected pointer is reserved for validate_reply_candidate --apply")
                    continue
                for field in REPLY_ROUND_SELECTED_POINTERS:
                    if _path_overlaps(pointer, f"{round_root}/{field}"):
                        raise ValueError("Reply V1 selected pointer is reserved for validate_reply_candidate --apply")
                status_path = f"{round_root}/status"
                if _path_overlaps(pointer, status_path):
                    current_status = round_state.get("status") if isinstance(round_state, dict) else None
                    if (
                        state is not None
                        and (
                            not isinstance(round_state, dict)
                            or current_status in REPLY_ROUND_PROTECTED_STATUSES
                            or current_status not in REPLY_ROUND_INITIAL_STATUSES
                        )
                    ):
                        raise ValueError("Reply V1 terminal round status is reserved for validate_reply_candidate --apply")
                    if (
                        pointer != status_path
                        or operation.get("op") != "replace"
                        or operation.get("value") not in REPLY_ROUND_INITIAL_STATUSES
                    ):
                        raise ValueError("Reply V1 terminal round status is reserved for validate_reply_candidate --apply")


def state_path(value: str) -> Path:
    path = Path(value).resolve()
    if path.name != "workflow_state.json" or WORKSPACE not in path.parents:
        raise argparse.ArgumentTypeError("state must be workspace/*/workflow_state.json")
    return path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True, type=state_path)
    parser.add_argument("--expected-revision", required=True, type=int)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--ops-json")
    mode.add_argument("--bind-runtime", action="store_true")
    mode.add_argument("--terminalize-runtime", action="store_true")
    mode.add_argument(
        "--terminalize-interrupted-report",
        dest="terminalize_interrupted_report",
        action="store_true",
    )
    mode.add_argument("--reject-paper-provenance", action="store_true")
    mode.add_argument("--record-capability-unavailable", action="store_true")
    mode.add_argument("--resume-interrupted", dest="resume_interrupted", action="store_true")
    mode.add_argument("--supersede-prelaunch", dest="supersede_prelaunch", action="store_true")
    parser.add_argument("--task-key")
    parser.add_argument("--attempt-id")
    parser.add_argument("--runtime-task-id")
    parser.add_argument("--runtime-generation", type=int)
    parser.add_argument("--superseded-by-attempt")
    parser.add_argument("--superseded-reason")
    parser.add_argument("--authorization-reason")
    parser.add_argument("--user-authorized", action="store_true")
    parser.add_argument("--terminal-status", choices=("failed", "interrupted"))
    parser.add_argument(
        "--report-role-failure-reason",
        choices=(REPORT_ROLE_RECOVERY_REASON,),
    )
    parser.add_argument("--expected-result-sha256")
    parser.add_argument("--native-session")
    parser.add_argument("--expected-native-sha256")
    parser.add_argument(
        "--missing-tool", action="append", default=[],
        help="required tool unavailable for --record-capability-unavailable (repeatable)",
    )
    parser.add_argument("--branch")
    parser.add_argument(
        "--allow-existing-invalid-output", action="store_true",
        help="with --terminalize-runtime --terminal-status failed, preserve a recognized Screen preflight-pointer, Paper MCP-failure, Web Fetch failure/quarantine, Fetch Web History service-failure, strictly validated WebSearch service_failure, validated patent Fetch failure, or strictly validator-failed Report draft",
    )
    args = parser.parse_args()
    try:
        if not args.supersede_prelaunch and (
            args.superseded_by_attempt is not None
            or args.superseded_reason is not None
            or args.authorization_reason is not None
            or args.user_authorized
        ):
            raise ValueError("pre-launch supersession arguments require --supersede-prelaunch")
        if args.bind_runtime:
            if (
                args.terminal_status is not None
                or args.allow_existing_invalid_output
                or args.report_role_failure_reason is not None
            ):
                raise ValueError("--terminal-status requires --terminalize-runtime")
            if any(value is not None for value in (
                args.expected_result_sha256, args.native_session, args.expected_native_sha256,
            )):
                raise ValueError("Paper provenance arguments require --reject-paper-provenance")
            if args.missing_tool or args.branch is not None:
                raise ValueError("capability checkpoint arguments require --record-capability-unavailable")
            if any(value is None for value in (args.task_key, args.attempt_id, args.runtime_task_id)):
                raise ValueError(
                    "--bind-runtime requires --task-key, --attempt-id, "
                    "and --runtime-task-id"
                )
            revision = bind_runtime_task(
                args.state,
                args.expected_revision,
                args.task_key,
                args.attempt_id,
                args.runtime_task_id,
                args.runtime_generation,
            )
            payload, _mode = read_state_readonly(args.state)
            bound_state = json.loads(payload.decode("utf-8"))
            bound_task = bound_state.get("tasks", {}).get(args.task_key)
            bound_attempts = bound_task.get("attempts") if isinstance(bound_task, dict) else None
            bound_matches = [
                attempt for attempt in bound_attempts or []
                if isinstance(attempt, dict) and attempt.get("attempt_id") == args.attempt_id
            ] if isinstance(bound_attempts, list) else []
            if len(bound_matches) != 1:
                raise ValueError("bound runtime attempt could not be reread")
            runtime_generation = bound_matches[0].get("runtime_generation")
        elif args.resume_interrupted:
            if any(value is None for value in (
                args.task_key,
                args.attempt_id,
                args.runtime_task_id,
                args.runtime_generation,
            )):
                raise ValueError(
                    "--resume-interrupted requires --task-key, --attempt-id, "
                    "--runtime-task-id, and --runtime-generation"
                )
            if (
                args.terminal_status is not None
                or args.allow_existing_invalid_output
                or args.report_role_failure_reason is not None
            ):
                raise ValueError("terminalization arguments require --terminalize-runtime")
            if any(value is not None for value in (
                args.expected_result_sha256, args.native_session, args.expected_native_sha256,
            )):
                raise ValueError("Paper provenance arguments require --reject-paper-provenance")
            if args.missing_tool or args.branch is not None:
                raise ValueError("capability checkpoint arguments require --record-capability-unavailable")
            revision = resume_interrupted_attempt(
                args.state,
                args.expected_revision,
                args.task_key,
                args.attempt_id,
                args.runtime_task_id,
                args.runtime_generation,
            )
            runtime_generation = args.runtime_generation
        elif args.supersede_prelaunch:
            if any(value is None for value in (
                args.task_key,
                args.attempt_id,
                args.superseded_by_attempt,
                args.superseded_reason,
                args.authorization_reason,
            )) or not args.user_authorized:
                raise ValueError(
                    "--supersede-prelaunch requires --task-key, --attempt-id, "
                    "--superseded-by-attempt, --superseded-reason, "
                    "--authorization-reason, and --user-authorized"
                )
            if any(value is not None for value in (
                args.runtime_task_id,
                args.runtime_generation,
                args.terminal_status,
                args.expected_result_sha256,
                args.native_session,
                args.expected_native_sha256,
            )) or args.allow_existing_invalid_output or args.missing_tool or args.branch is not None or args.report_role_failure_reason is not None:
                raise ValueError("pre-launch supersession cannot use runtime, terminalization, or capability arguments")
            revision = supersede_prelaunch_attempt(
                args.state,
                args.expected_revision,
                args.task_key,
                args.attempt_id,
                args.superseded_by_attempt,
                args.superseded_reason,
                args.authorization_reason,
            )
        elif args.terminalize_interrupted_report:
            if any(value is None for value in (
                args.task_key,
                args.attempt_id,
                args.runtime_task_id,
                args.runtime_generation,
                args.report_role_failure_reason,
            )):
                raise ValueError(
                    "--terminalize-interrupted-report requires --task-key, --attempt-id, "
                    "--runtime-task-id, --runtime-generation, and --report-role-failure-reason"
                )
            if args.terminal_status is not None or args.allow_existing_invalid_output:
                raise ValueError(
                    "--terminalize-interrupted-report has its own fixed failed status"
                )
            if any(value is not None for value in (
                args.expected_result_sha256, args.native_session, args.expected_native_sha256,
            )):
                raise ValueError("Paper provenance arguments require --reject-paper-provenance")
            if args.missing_tool or args.branch is not None:
                raise ValueError("capability checkpoint arguments require --record-capability-unavailable")
            revision = terminalize_interrupted_report_failure(
                args.state,
                args.expected_revision,
                args.task_key,
                args.attempt_id,
                args.runtime_task_id,
                args.runtime_generation,
                args.report_role_failure_reason,
            )
            runtime_generation = args.runtime_generation
        elif args.record_capability_unavailable:
            if any(value is None for value in (
                args.task_key, args.attempt_id,
            )):
                raise ValueError(
                    "--record-capability-unavailable requires --task-key and --attempt-id"
                )
            if args.runtime_task_id is not None or args.runtime_generation is not None:
                raise ValueError(
                    "runtime binding arguments require --bind-runtime or --terminalize-runtime"
                )
            if any(value is not None for value in (
                args.expected_result_sha256, args.native_session, args.expected_native_sha256,
            )):
                raise ValueError("Paper provenance arguments require --reject-paper-provenance")
            if args.report_role_failure_reason is not None:
                raise ValueError(
                    "Report role failure arguments require --terminalize-interrupted-report"
                )
            revision = record_capability_unavailable(
                args.state,
                args.expected_revision,
                args.task_key,
                args.attempt_id,
                args.missing_tool,
                branch=args.branch,
            )
        elif args.terminalize_runtime:
            if any(value is None for value in (
                args.task_key, args.attempt_id, args.runtime_task_id,
                args.runtime_generation, args.terminal_status,
            )):
                raise ValueError(
                    "--terminalize-runtime requires --task-key, --attempt-id, "
                    "--runtime-task-id, --runtime-generation, and --terminal-status"
                )
            if any(value is not None for value in (
                args.expected_result_sha256, args.native_session, args.expected_native_sha256,
            )):
                raise ValueError("Paper provenance arguments require --reject-paper-provenance")
            if args.report_role_failure_reason is not None:
                raise ValueError(
                    "Report role failure arguments require --terminalize-interrupted-report"
                )
            revision = terminalize_runtime_task(
                args.state,
                args.expected_revision,
                args.task_key,
                args.attempt_id,
                args.runtime_task_id,
                args.runtime_generation,
                args.terminal_status,
                args.allow_existing_invalid_output,
            )
            runtime_generation = args.runtime_generation
        elif args.reject_paper_provenance:
            if any(value is None for value in (
                args.task_key,
                args.attempt_id,
                args.runtime_task_id,
                args.runtime_generation,
                args.expected_result_sha256,
                args.native_session,
                args.expected_native_sha256,
            )):
                raise ValueError(
                    "--reject-paper-provenance requires --task-key, --attempt-id, "
                    "--runtime-task-id, --runtime-generation, --expected-result-sha256, "
                    "--native-session, and --expected-native-sha256"
                )
            if args.terminal_status is not None or args.allow_existing_invalid_output:
                raise ValueError("--reject-paper-provenance cannot use terminalization arguments")
            if args.report_role_failure_reason is not None:
                raise ValueError(
                    "Report role failure arguments require --terminalize-interrupted-report"
                )
            if args.missing_tool or args.branch is not None:
                raise ValueError("--reject-paper-provenance cannot use capability arguments")
            revision = reject_paper_provenance(
                args.state,
                args.expected_revision,
                args.task_key,
                args.attempt_id,
                args.runtime_task_id,
                args.runtime_generation,
                args.expected_result_sha256,
                args.native_session,
                args.expected_native_sha256,
            )
            runtime_generation = args.runtime_generation
        else:
            if any(value is not None for value in (
                args.task_key, args.attempt_id, args.runtime_task_id,
                args.runtime_generation, args.terminal_status,
            )) or any(value is not None for value in (
                args.expected_result_sha256, args.native_session, args.expected_native_sha256,
            )) or args.allow_existing_invalid_output or args.missing_tool or args.branch is not None or args.report_role_failure_reason is not None:
                raise ValueError("runtime binding arguments require --bind-runtime")
            operations = json.loads(args.ops_json)
            revision = update_state(
                args.state, args.expected_revision, operations, protect_reply_selection=True
            )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    result = {"state": str(args.state), "revision": revision}
    if args.bind_runtime or args.terminalize_runtime or args.terminalize_interrupted_report or args.reject_paper_provenance or args.record_capability_unavailable or args.resume_interrupted or args.supersede_prelaunch:
        result.update({
            "task_key": args.task_key,
            "attempt_id": args.attempt_id,
        })
    if args.bind_runtime or args.terminalize_runtime or args.terminalize_interrupted_report or args.reject_paper_provenance or args.resume_interrupted:
        result.update({
            "runtime_task_id": args.runtime_task_id,
            "runtime_generation": runtime_generation,
        })
    if args.terminalize_runtime:
        result["terminal_status"] = args.terminal_status
    if args.terminalize_interrupted_report:
        result["terminal_status"] = "failed"
        result["report_role_failure_reason"] = args.report_role_failure_reason
    if args.reject_paper_provenance:
        result["terminal_status"] = "failed"
    if args.supersede_prelaunch:
        result["superseded_by_attempt"] = args.superseded_by_attempt
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
