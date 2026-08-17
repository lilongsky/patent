#!/usr/bin/env python3
"""Atomically apply one restricted patch transaction to workflow_state.json."""

from __future__ import annotations

import argparse
import base64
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
REPLY_STAGE_TASK_ROOT_RE = re.compile(
    r"^/tasks/(?:(?:amendment-review|reply-review-precheck|reply-review|reply)(?:~1|:)oa_\d{2}"
    r"|case-document(?:~1|:)oa_\d{2}(?:~1|:)[a-z][a-z0-9_]*"
    r"|reply-feature(?:~1|:)oa_\d{2}"
    r"|reply-compare(?:~1|:)oa_\d{2}(?:~1|:)[A-Za-z0-9._:-]+"
    r"|reply-judge(?:~1|:)oa_\d{2})$"
)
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
    "oa_task_info_snapshot_file",
})
REPLY_ATTEMPT_METADATA_FIELDS = frozenset({
    "result_sha256",
})
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ATTEMPT_ID_RE = re.compile(r"^attempt_(\d{3})$")
MANUAL_ACCEPT_COPY_SCOPES = frozenset({"retry_limit", "attempt_copy", "manual_accept"})
RECOVERY_VERSION = 1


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
        if protect_reply_selection:
            reject_cli_reply_selection_operations(operations, original)
        reject_immutable_attempt_status_operations(operations, original)
        validate_user_accepted_attempt_copy_operations(state_path, original, operations)
        if isinstance(operations, list):
            operations = [
                *operations,
                *_root_selection_snapshot_operations(
                    state_path, original, operations, created=created_root_snapshots
                ),
            ]
        apply_operations(original, operations)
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


def reject_immutable_attempt_status_operations(
    operations: object, state: dict[str, Any] | None = None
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
            allowed = {"failed"} if status == "failed" else {"interrupted", "late_completed"}
            if len(matches) == 1 and matches[0].get("status") in allowed:
                continue
            raise ValueError(
                "failed attempts are immutable; create a new attempt"
                if status == "failed"
                else "interrupted attempts may only remain interrupted or become late_completed"
            )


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
            if feature_errors:
                raise ValueError(
                    f"root selection {task_key!r}: Feature candidate failed validation: {feature_errors[0]}"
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
    rounds = state.get("reply_rounds") if isinstance(state, dict) else None
    return isinstance(rounds, dict) and parts[1] in rounds and parts[2] in REPLY_ROUND_IDENTITY_FIELDS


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
            raise ValueError("Reply V1 selection/status is reserved for validate_reply_candidate --apply")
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
    parser.add_argument("--ops-json", required=True)
    args = parser.parse_args()
    try:
        operations = json.loads(args.ops_json)
        revision = update_state(
            args.state, args.expected_revision, operations, protect_reply_selection=True
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"state": str(args.state), "revision": revision}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
