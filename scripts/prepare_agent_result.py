#!/usr/bin/env python3
"""Prepare, validate and publish one immutable agent result.

The helper deliberately owns only the attempt-local preflight files and the
official result byte installation.  Workflow state, attempt registration,
selection and runtime bindings remain owned by their existing helpers.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime as _datetime
import errno
import hashlib
import importlib.util
import io
import json
import os
import re
import secrets
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = ROOT / ".codex" / "result-templates"
CATALOG_PATH = TEMPLATE_DIR / "catalog.json"
PLACEHOLDER = "__REQUIRED__"
TRACKING_NAME = "result.preflight.state.json"
DRAFT_NAME = "result.preflight.json"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DATE_RE = re.compile(r"^[0-9]{8}$")
INIT_BINDING_WAIT_SECONDS = 15.0
INIT_BINDING_POLL_SECONDS = 0.1


class DuplicateJSONKey(ValueError):
    """Raised when strict JSON sees a duplicate object member."""


class InvalidJSONConstant(ValueError):
    """Raised for the non-JSON NaN and Infinity extensions."""


class FatalError(RuntimeError):
    """An integrity, state, path or publication failure."""

    def __init__(self, code: str, pointer: str = "") -> None:
        self.code = code
        self.pointer = pointer
        super().__init__(code)


class DraftInvalid(RuntimeError):
    """The current draft needs repair and may consume a repair slot."""

    def __init__(self, issues: list[dict[str, str]]) -> None:
        self.issues = issues
        super().__init__("draft validation failed")


class ReceiptArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        raise FatalError("argument_error", "")


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SECURITY = _load_module("prepare_agent_result_security", ROOT / "scripts" / "reply_security.py")
STATE = _load_module("prepare_agent_result_state", ROOT / "scripts" / "update_workflow_state.py")
WORKFLOW = _load_module("prepare_agent_result_workflow", ROOT / "scripts" / "validate_workflow_contract.py")
REPLY = _load_module("prepare_agent_result_reply", ROOT / "scripts" / "validate_reply_candidate.py")
REPLY_START = _load_module("prepare_agent_result_reply_start", ROOT / "scripts" / "start_reply_stage_attempt.py")


def pointer_token(value: object) -> str:
    return str(value).replace("~", "~0").replace("/", "~1")


def join_pointer(pointer: str, token: object) -> str:
    return f"{pointer}/{pointer_token(token)}"


def issue(code: str, pointer: str = "") -> dict[str, str]:
    if not isinstance(pointer, str) or (pointer and not pointer.startswith("/")):
        pointer = ""
    return {"code": code, "pointer": pointer}


def _strict_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateJSONKey(key)
        result[key] = value
    return result


def strict_json(data: bytes | str, *, require_object: bool = False) -> object:
    if isinstance(data, bytes):
        text = data.decode("utf-8")
    else:
        text = data
    def reject_constant(value: str) -> object:
        raise InvalidJSONConstant(value)

    value = json.loads(
        text,
        object_pairs_hook=_strict_pairs,
        parse_constant=reject_constant,
    )
    if require_object and not isinstance(value, dict):
        raise TypeError("JSON value is not an object")
    return value


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode("utf-8")


def _ctime_ns(info: os.stat_result) -> int:
    return getattr(info, "st_ctime_ns", int(info.st_ctime * 1_000_000_000))


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        _ctime_ns(info),
        info.st_nlink,
    )


def _directory_identity(info: os.stat_result) -> tuple[int, int]:
    return (info.st_dev, info.st_ino)


def _read_fd(fd: int, path: Path, label: str, pointer: str, code: str):
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise FatalError(code, pointer)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(fd)
        if _identity(after) != _identity(before):
            raise FatalError(f"{code}_changed", pointer)
        data = b"".join(chunks)
        return SECURITY.Snapshot(path, _identity(before), _sha256(data), data)
    except FatalError:
        raise
    except OSError as exc:
        raise FatalError(code, pointer) from exc


def _safe_read_relative(
    root: Path,
    relative: str,
    label: str,
    pointer: str,
    code: str,
):
    try:
        path = SECURITY.lexical_path(root, relative)
        with SECURITY.open_parent(root, relative) as (parent_fd, leaf):
            flags = (
                os.O_RDONLY
                | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            fd = os.open(leaf, flags, dir_fd=parent_fd)
            try:
                return _read_fd(fd, path, label, pointer, code)
            finally:
                os.close(fd)
    except FatalError:
        raise
    except FileNotFoundError as exc:
        raise FatalError(code, pointer) from exc
    except (OSError, ValueError, SECURITY.SecurityError) as exc:
        raise FatalError(code, pointer) from exc


def _read_state_payload(task_dir: Path, payload: bytes):
    try:
        value = strict_json(payload, require_object=True)
    except DuplicateJSONKey as exc:
        raise FatalError("state_duplicate_key", "") from exc
    except UnicodeError as exc:
        raise FatalError("state_non_utf8", "") from exc
    except (InvalidJSONConstant, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise FatalError("state_invalid", "") from exc
    return task_dir / "workflow_state.json", value


_STATE_FLAGS_LOCK = threading.RLock()


def _with_recovered_state(state_path: Path, callback: Callable[[bytes, int], Any]) -> Any:
    """Use the approved state lock while making its leaf opens nonblocking."""
    original = getattr(STATE, "_file_flags", None)
    if original is None:
        return STATE.with_recovered_state(state_path, callback)
    with _STATE_FLAGS_LOCK:
        STATE._file_flags = lambda: original() | getattr(os, "O_NONBLOCK", 0)
        try:
            return STATE.with_recovered_state(state_path, callback)
        finally:
            STATE._file_flags = original


def _state_snapshot(task_dir: Path) -> tuple[Path, Any, dict[str, Any]]:
    state_path = task_dir / "workflow_state.json"
    # Reject a FIFO/special leaf before entering the state helper.  Its own
    # reads are also switched to O_NONBLOCK by _with_recovered_state.
    _safe_read_relative(
        task_dir,
        "workflow_state.json",
        "workflow state",
        "/workflow_state.json",
        "state_untrusted",
    )
    captured: dict[str, Any] = {}

    def capture(payload: bytes, mode: int) -> None:
        captured["payload"] = payload
        captured["mode"] = mode

    try:
        _with_recovered_state(state_path, capture)
    except FatalError:
        raise
    except Exception as exc:
        raise FatalError("state_untrusted", "/workflow_state.json") from exc
    payload = captured.get("payload")
    if not isinstance(payload, bytes):
        raise FatalError("state_untrusted", "/workflow_state.json")
    _path, value = _read_state_payload(task_dir, payload)
    snapshot = type(
        "StateSnapshot",
        (),
        {"path": state_path, "identity": None, "digest": _sha256(payload), "data": payload},
    )()
    return state_path, snapshot, value


def _as_absolute_task(raw: Path) -> Path:
    if not raw.is_absolute():
        raise FatalError("task_not_absolute", "")
    # Do not resolve the task path.  read_path/open_parent perform the
    # component-by-component no-follow check and retain the lexical root.
    path = Path(os.path.abspath(str(raw)))
    normalize = getattr(SECURITY, "_normalize_system_alias", lambda value: Path(value))
    return normalize(path)


def _relative(root: Path, value: object, pointer: str) -> Path:
    if not isinstance(value, str) or not value:
        raise FatalError("path_invalid", pointer)
    try:
        return SECURITY.lexical_path(root, value)
    except Exception as exc:
        raise FatalError("path_escape", pointer) from exc


def _relative_name(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _open_attempt_directory(task_dir: Path, relative: str, pointer: str) -> tuple[int, tuple[int, int]]:
    try:
        with SECURITY.open_parent(task_dir, relative) as (parent_fd, leaf):
            flags = (
                os.O_RDONLY
                | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            fd = os.open(leaf, flags, dir_fd=parent_fd)
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            os.close(fd)
            raise FatalError("attempt_dir_untrusted", pointer)
        return fd, _directory_identity(info)
    except FatalError:
        raise
    except Exception as exc:
        raise FatalError("attempt_dir_untrusted", pointer) from exc


def _verify_attempt_directory(task_dir: Path, context: dict[str, Any]) -> None:
    current_fd = -1
    try:
        current_fd, current_identity = _open_attempt_directory(
            task_dir, context["attempt_dir_rel"], "/attempt_dir"
        )
        held = os.fstat(context["attempt_fd"])
        if not stat.S_ISDIR(held.st_mode) or current_identity != context["attempt_identity"]:
            raise FatalError("attempt_dir_drift", "/attempt_dir")
        if _directory_identity(held) != context["attempt_identity"]:
            raise FatalError("attempt_dir_drift", "/attempt_dir")
    finally:
        if current_fd >= 0:
            os.close(current_fd)


def _capture_validation_directory_guard(context: dict[str, Any]) -> None:
    info = os.fstat(context["attempt_fd"])
    if not stat.S_ISDIR(info.st_mode):
        raise FatalError("attempt_dir_untrusted", "/attempt_dir")
    context["validation_attempt_ctime_ns"] = _ctime_ns(info)


def _verify_validation_directory_guard(task_dir: Path, context: dict[str, Any]) -> None:
    _verify_attempt_directory(task_dir, context)
    info = os.fstat(context["attempt_fd"])
    if _ctime_ns(info) != context.get("validation_attempt_ctime_ns"):
        raise FatalError("attempt_dir_changed", "/attempt_dir")


def _leaf_stat(directory_fd: int, leaf: str) -> os.stat_result | None:
    try:
        return os.stat(leaf, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise FatalError("path_unreadable", "") from exc


def _read_attempt_leaf(
    context: dict[str, Any],
    leaf: str,
    label: str,
    pointer: str,
    code: str,
):
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(leaf, flags, dir_fd=context["attempt_fd"])
        try:
            return _read_fd(fd, context["attempt_dir"] / leaf, label, pointer, code)
        finally:
            os.close(fd)
    except FatalError:
        raise
    except FileNotFoundError as exc:
        raise FatalError(code, pointer) from exc
    except OSError as exc:
        raise FatalError(code, pointer) from exc


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _new_leaf_temp(directory_fd: int, leaf: str) -> tuple[int, str]:
    for _ in range(32):
        name = f".{leaf}.{secrets.token_hex(12)}.tmp"
        try:
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0),
                0o600,
                dir_fd=directory_fd,
            )
            return fd, name
        except FileExistsError:
            continue
    raise OSError("cannot allocate private temporary")


def _install_attempt_leaf(context: dict[str, Any], leaf: str, data: bytes) -> None:
    fd, temporary = _new_leaf_temp(context["attempt_fd"], leaf)
    try:
        try:
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(
                temporary,
                leaf,
                src_dir_fd=context["attempt_fd"],
                dst_dir_fd=context["attempt_fd"],
                follow_symlinks=False,
            )
        except FileExistsError:
            raise
        os.fsync(context["attempt_fd"])
    finally:
        try:
            os.unlink(temporary, dir_fd=context["attempt_fd"])
        except FileNotFoundError:
            pass


def _unlink_attempt_leaf(context: dict[str, Any], leaf: str) -> None:
    os.unlink(leaf, dir_fd=context["attempt_fd"])
    os.fsync(context["attempt_fd"])


def _validate_artifact_path(root: Path, relative: object, pointer: str) -> None:
    if not isinstance(relative, str):
        raise FatalError("artifact_path_invalid", pointer)
    try:
        parts = SECURITY.relative_parts(relative)
        SECURITY.lexical_path(root, relative)
        with SECURITY.open_parent(root, "__artifact_probe__") as (root_fd, _leaf):
            current = os.dup(root_fd)
        try:
            for index, part in enumerate(parts):
                try:
                    info = os.stat(part, dir_fd=current, follow_symlinks=False)
                except FileNotFoundError:
                    return
                if stat.S_ISLNK(info.st_mode):
                    raise FatalError("artifact_path_symlink", pointer)
                if index == len(parts) - 1:
                    return
                if not stat.S_ISDIR(info.st_mode):
                    raise FatalError("artifact_path_untrusted", pointer)
                child = os.open(
                    part,
                    os.O_RDONLY
                    | getattr(os, "O_NONBLOCK", 0)
                    | getattr(os, "O_DIRECTORY", 0)
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=current,
                )
                os.close(current)
                current = child
        finally:
            os.close(current)
    except FatalError:
        raise
    except Exception as exc:
        raise FatalError("artifact_path_invalid", pointer) from exc


def _task_key_reply_context(task_key: str) -> tuple[str, int, str | None] | None:
    patterns = (
        (r"^reply-feature:oa_(\d{2})$", "reply-feature"),
        (r"^reply-judge:oa_(\d{2})$", "reply-judge"),
    )
    for pattern, stage in patterns:
        match = re.fullmatch(pattern, task_key)
        if match:
            return stage, int(match.group(1)), None
    match = re.fullmatch(r"^reply-compare:oa_(\d{2}):([A-Za-z0-9._:-]+)$", task_key)
    if match:
        return "reply-compare", int(match.group(1)), match.group(2)
    return None


def _is_reply_task(task_key: str) -> bool:
    return _task_key_reply_context(task_key) is not None


def _expected_root_agent(task_key: str, task: dict[str, Any]) -> str:
    agent = task.get("agent")
    if agent not in {"feature", "screen", "compare", "judge"}:
        raise FatalError("unsupported_agent", "/tasks")
    if _is_reply_task(task_key):
        raise FatalError("task_namespace_mismatch", "/tasks")
    return agent


def _selected_preflight_string(value: object, draft_rel: str, tracking_rel: str) -> bool:
    if isinstance(value, str):
        return value.rsplit("/", 1)[-1] in {DRAFT_NAME, TRACKING_NAME}
    return False


def _scan_for_preflight(value: object, draft_rel: str, tracking_rel: str, pointer: str = "") -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            child_pointer = join_pointer(pointer, key)
            _scan_for_preflight(child, draft_rel, tracking_rel, child_pointer)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            child_pointer = join_pointer(pointer, index)
            if _selected_preflight_string(child, draft_rel, tracking_rel):
                raise FatalError("preflight_registered", child_pointer)
            _scan_for_preflight(child, draft_rel, tracking_rel, child_pointer)
    elif _selected_preflight_string(value, draft_rel, tracking_rel):
        raise FatalError("preflight_registered", pointer)


def _unique_attempt(task: dict[str, Any], attempt_id: str) -> tuple[int, dict[str, Any]]:
    attempts = task.get("attempts")
    if not isinstance(attempts, list):
        raise FatalError("attempts_invalid", "/tasks")
    matches = [(i, item) for i, item in enumerate(attempts) if isinstance(item, dict) and item.get("attempt_id") == attempt_id]
    if len(matches) != 1:
        raise FatalError("attempt_not_unique", "/tasks")
    return matches[0]


def _marker(task_key: str, attempt_id: str, running: object) -> tuple[int, dict[str, Any]]:
    if not isinstance(running, list):
        raise FatalError("running_tasks_invalid", "/running_tasks")
    matches = [(i, item) for i, item in enumerate(running) if isinstance(item, dict) and item.get("task_key") == task_key and item.get("attempt_id") == attempt_id]
    if len(matches) != 1:
        raise FatalError("running_marker_not_unique", "/running_tasks")
    return matches[0]


def _binding(
    task_dir: Path,
    state: dict[str, Any],
    task_key: str,
    attempt_id: str,
    *,
    phase: str,
) -> dict[str, Any]:
    tasks = state.get("tasks")
    if not isinstance(tasks, dict) or not isinstance(tasks.get(task_key), dict):
        raise FatalError("task_not_registered", "/tasks")
    task = tasks[task_key]
    reply_context = _task_key_reply_context(task_key)
    if reply_context is None:
        agent = _expected_root_agent(task_key, task)
        if task.get("reply_round_id") is not None:
            raise FatalError("task_namespace_mismatch", join_pointer(join_pointer("/tasks", task_key), "reply_round_id"))
    else:
        agent = {"reply-feature": "feature", "reply-compare": "compare", "reply-judge": "judge"}[reply_context[0]]
        if task.get("agent") != agent:
            raise FatalError("attempt_agent_mismatch", join_pointer(join_pointer("/tasks", task_key), "agent"))
        if task.get("reply_round_id") != f"oa_{reply_context[1]:02d}_reply":
            raise FatalError("reply_round_mismatch", join_pointer(join_pointer("/tasks", task_key), "reply_round_id"))
    attempt_index, attempt = _unique_attempt(task, attempt_id)
    if task.get("status") != "running":
        raise FatalError("task_not_running", join_pointer(join_pointer("/tasks", task_key), "status"))
    if task.get("selected_attempt") is not None:
        raise FatalError("task_selected", join_pointer(join_pointer("/tasks", task_key), "selected_attempt"))
    if attempt.get("status") != "running":
        raise FatalError("attempt_not_running", join_pointer(join_pointer(join_pointer("/tasks", task_key), "attempts"), attempt_index))
    if "agent" in attempt and attempt.get("agent") != agent:
        raise FatalError("attempt_agent_mismatch", join_pointer(join_pointer(join_pointer("/tasks", task_key), "attempts"), attempt_index))
    other_running = [item for item in task.get("attempts", []) if isinstance(item, dict) and item.get("status") == "running"]
    if len(other_running) != 1 or other_running[0] is not attempt:
        raise FatalError("attempt_running_not_unique", join_pointer(join_pointer("/tasks", task_key), "attempts"))

    marker_index, marker = _marker(task_key, attempt_id, state.get("running_tasks"))
    task_markers = [
        item for item in state.get("running_tasks", [])
        if isinstance(item, dict) and item.get("task_key") == task_key
    ]
    if len(task_markers) != 1:
        raise FatalError("running_marker_not_unique", "/running_tasks")
    attempt_pointer = join_pointer(
        join_pointer(join_pointer("/tasks", task_key), "attempts"), attempt_index
    )
    marker_pointer = join_pointer("/running_tasks", marker_index)
    local_coordinator = (
        attempt.get("contract_version") == 7
        and isinstance(attempt.get("executor"), dict)
        and attempt["executor"].get("mode") == "coordinator"
        and "runtime_task_id" not in attempt
        and "runtime_generation" not in attempt
        and "runtime_task_id" not in marker
        and "runtime_generation" not in marker
    )
    if not local_coordinator:
        for field in ("runtime_task_id", "runtime_generation"):
            if field not in attempt:
                raise FatalError("runtime_binding_missing", join_pointer(attempt_pointer, field))
            if field not in marker:
                raise FatalError("runtime_binding_missing", join_pointer(marker_pointer, field))
        for value, pointer in (
            (attempt.get("runtime_task_id"), join_pointer(attempt_pointer, "runtime_task_id")),
            (marker.get("runtime_task_id"), join_pointer(marker_pointer, "runtime_task_id")),
        ):
            if not isinstance(value, str) or not value.strip():
                raise FatalError("runtime_binding_invalid", pointer)
        for value, pointer in (
            (attempt.get("runtime_generation"), join_pointer(attempt_pointer, "runtime_generation")),
            (marker.get("runtime_generation"), join_pointer(marker_pointer, "runtime_generation")),
        ):
            if type(value) is not int or value <= 0:
                raise FatalError("runtime_binding_invalid", pointer)
        for field in ("runtime_task_id", "runtime_generation"):
            if marker.get(field) != attempt.get(field):
                raise FatalError("runtime_binding_mismatch", join_pointer(marker_pointer, field))
    expected = {
        "task_key": task_key,
        "agent": agent,
        "attempt_id": attempt_id,
        "attempt_dir": attempt.get("attempt_dir"),
        "output_file": attempt.get("output_file"),
        "input_files": attempt.get("input_files"),
        "runtime_task_id": attempt.get("runtime_task_id"),
        "runtime_generation": attempt.get("runtime_generation"),
        "status": "running",
    }
    for field, expected_value in expected.items():
        if marker.get(field) != expected_value:
            raise FatalError("running_marker_mismatch", join_pointer(join_pointer("/running_tasks", marker_index), field))
    inputs = attempt.get("input_files")
    if not isinstance(inputs, list) or not inputs or any(not isinstance(item, str) or not item for item in inputs) or len(set(inputs)) != len(inputs):
        raise FatalError("input_files_invalid", join_pointer(join_pointer(join_pointer("/tasks", task_key), "attempts"), attempt_index))
    artifacts = attempt.get("artifact_files", [])
    if not isinstance(artifacts, list) or any(not isinstance(item, str) for item in artifacts):
        raise FatalError("artifact_files_invalid", join_pointer(join_pointer(join_pointer("/tasks", task_key), "attempts"), attempt_index))
    attempt_dir_rel = attempt.get("attempt_dir")
    output_rel = attempt.get("output_file")
    if not isinstance(attempt_dir_rel, str) or not isinstance(output_rel, str):
        raise FatalError("attempt_paths_invalid", join_pointer(join_pointer(join_pointer("/tasks", task_key), "attempts"), attempt_index))
    attempt_dir = _relative(task_dir, attempt_dir_rel, "/attempt_dir")
    if phase == "init" and reply_context is None:
        try:
            SECURITY.make_directory(task_dir, attempt_dir_rel, exist_ok=True)
        except Exception as exc:
            raise FatalError("attempt_dir_create_failed", "/attempt_dir") from exc
    attempt_fd, attempt_identity = _open_attempt_directory(task_dir, attempt_dir_rel, "/attempt_dir")
    output_path = _relative(task_dir, output_rel, "/output_file")
    try:
        output_path.relative_to(attempt_dir)
    except ValueError as exc:
        raise FatalError("output_outside_attempt", "/output_file") from exc
    expected_output = attempt_dir / "result.json"
    if output_path != expected_output:
        raise FatalError("output_path_mismatch", "/output_file")
    draft_path = attempt_dir / DRAFT_NAME
    tracking_path = attempt_dir / TRACKING_NAME
    draft_rel = _relative_name(task_dir, draft_path)
    tracking_rel = _relative_name(task_dir, tracking_path)
    if any(item in {draft_rel, tracking_rel} for item in inputs):
        raise FatalError("preflight_registered", "/input_files")
    if any(item in {draft_rel, tracking_rel} for item in artifacts):
        raise FatalError("preflight_registered", "/artifact_files")
    _scan_for_preflight(state, draft_rel, tracking_rel)
    for index, artifact in enumerate(artifacts):
        _validate_artifact_path(task_dir, artifact, join_pointer("/artifact_files", index))
    output_info = _leaf_stat(attempt_fd, "result.json")
    draft_info = _leaf_stat(attempt_fd, DRAFT_NAME)
    tracking_info = _leaf_stat(attempt_fd, TRACKING_NAME)
    if phase == "init":
        if output_info is not None:
            os.close(attempt_fd)
            raise FatalError("output_collision", "/output_file")
        if draft_info is not None:
            os.close(attempt_fd)
            raise FatalError("preflight_collision", "/draft_file")
        if tracking_info is not None:
            os.close(attempt_fd)
            raise FatalError("preflight_collision", "/tracking_file")
    else:
        if draft_info is None:
            os.close(attempt_fd)
            raise FatalError("draft_missing", "/draft_file")
        if tracking_info is None:
            os.close(attempt_fd)
            raise FatalError("tracking_missing", "/tracking_file")
        if not stat.S_ISREG(draft_info.st_mode) or draft_info.st_nlink != 1:
            os.close(attempt_fd)
            raise FatalError("draft_untrusted", "/draft_file")
        if not stat.S_ISREG(tracking_info.st_mode) or tracking_info.st_nlink != 1:
            os.close(attempt_fd)
            raise FatalError("tracking_untrusted", "/tracking_file")
    input_snapshots: list[dict[str, Any]] = []
    try:
        for index, relative in enumerate(inputs):
            pointer = join_pointer("/input_files", index)
            if not isinstance(relative, str):
                raise FatalError("input_path_invalid", pointer)
            snapshot = _safe_read_relative(
                task_dir, relative, "registered input", pointer, "input_untrusted"
            )
            input_snapshots.append(
                {
                    "path": relative,
                    "sha256": snapshot.digest,
                    "identity": list(snapshot.identity),
                    "snapshot": snapshot,
                }
            )
    except Exception:
        os.close(attempt_fd)
        raise
    return {
        "task_key": task_key,
        "attempt_id": attempt_id,
        "task": task,
        "attempt": attempt,
        "attempt_index": attempt_index,
        "marker": marker,
        "marker_index": marker_index,
        "agent": agent,
        "runtime_task_id": attempt.get("runtime_task_id"),
        "runtime_generation": attempt.get("runtime_generation"),
        "reply_context": reply_context,
        "attempt_dir_rel": attempt_dir_rel,
        "output_rel": output_rel,
        "input_files": list(inputs),
        "input_snapshots": input_snapshots,
        "attempt_dir": attempt_dir,
        "attempt_fd": attempt_fd,
        "attempt_identity": attempt_identity,
        "output_path": output_path,
        "draft_path": draft_path,
        "tracking_path": tracking_path,
        "draft_rel": draft_rel,
        "tracking_rel": tracking_rel,
    }


def _init_binding(
    task_dir: Path,
    task_key: str,
    attempt_id: str,
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    """Read the init binding, tolerating only a short post-spawn bind race.

    Native agent launch returns a runtime id before the coordinator can commit
    that id to both the task attempt and its running marker.  The specialist
    may therefore reach ``--init`` during that small window.  Re-read the
    state only while the binding is specifically missing; every other state,
    path, identity, or validation error remains immediate.  The helper never
    writes or infers a runtime binding.
    """
    deadline = time.monotonic() + INIT_BINDING_WAIT_SECONDS
    first_missing: FatalError | None = None
    while True:
        state_path, _state_meta, state_value = _state_snapshot(task_dir)
        try:
            context = _binding(task_dir, state_value, task_key, attempt_id, phase="init")
            return state_path, state_value, context
        except FatalError as exc:
            if exc.code != "runtime_binding_missing":
                raise
            if first_missing is None:
                first_missing = exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise first_missing
            time.sleep(min(INIT_BINDING_POLL_SECONDS, remaining))


def _close_context(context: dict[str, Any] | None) -> None:
    if not isinstance(context, dict):
        return
    fd = context.pop("attempt_fd", None)
    if isinstance(fd, int):
        try:
            os.close(fd)
        except OSError:
            pass


def _parse_json_file(path: Path, label: str) -> object | None:
    try:
        snapshot = SECURITY.read_path(path, label)
        return strict_json(snapshot.data)
    except Exception:
        return None


def _round_entry(state: dict[str, Any], task_key: str) -> dict[str, Any]:
    direct = state.get("round_entry")
    if isinstance(direct, dict):
        return direct
    rounds = state.get("rounds")
    if isinstance(rounds, dict):
        # Multi-batch Screen tasks carry the round identity on the registered
        # task.  A task key such as ``screen:round_001:2`` is a batch key, so
        # its final colon-delimited suffix is not itself a round id.
        tasks = state.get("tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) else None
        round_id = task.get("round_id") if isinstance(task, dict) else None
        if isinstance(round_id, str) and isinstance(rounds.get(round_id), dict):
            return rounds[round_id]
        # Older state may omit task.round_id while still recording the
        # authoritative ordered Screen task keys on the round.
        for entry in rounds.values():
            if not isinstance(entry, dict):
                continue
            screen_task_keys = entry.get("screen_task_keys")
            if isinstance(screen_task_keys, list) and task_key in screen_task_keys:
                return entry
    suffix = task_key.split(":", 1)[1] if ":" in task_key else None
    if isinstance(rounds, dict):
        if isinstance(suffix, str) and isinstance(rounds.get(suffix), dict):
            return rounds[suffix]
        current = state.get("current_patent_gap_round_id")
        if isinstance(current, str) and isinstance(rounds.get(current), dict):
            return rounds[current]
    return {}


def _input_objects(task_dir: Path, context: dict[str, Any]) -> list[tuple[str, object]]:
    objects: list[tuple[str, object]] = []
    for item in context["input_snapshots"]:
        try:
            value = strict_json(item["snapshot"].data)
        except (UnicodeError, ValueError, TypeError, json.JSONDecodeError):
            continue
        objects.append((item["path"], value))
    return objects


def _find_input(objects: list[tuple[str, object]], predicate: Callable[[dict[str, Any]], bool]) -> dict[str, Any] | None:
    for path, value in objects:
        if isinstance(value, dict) and predicate(value):
            result = dict(value)
            result["_source_file"] = path
            return result
    return None


def _projection(task_dir: Path, state: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    task_key = context.get("task_key") or context["task"].get("task_key", "")
    # State selector values are scoped to the registered task, not copied into
    # workflow_state.  Preserve all state values while adding the canonical
    # task/round projection used by catalog selectors.
    state_projection = dict(state)
    task = context["task"]
    state_projection["reply_round_id"] = task.get("reply_round_id")
    state_projection["round_entry"] = _round_entry(state, task_key)
    objects = _input_objects(task_dir, context)
    feature = _find_input(objects, lambda value: isinstance(value.get("atomic_features"), list) and value.get("feature_scope") in {"claim_only", None})
    search = _find_input(objects, lambda value: "search_goal" in value and ("retrieval_contract_version" in value or "patsnap_queries" in value or "search_queries" in value))
    if not state_projection["round_entry"] and search is not None:
        search_round_id = search.get("round_id")
        rounds = state.get("rounds")
        if isinstance(search_round_id, str) and isinstance(rounds, dict) and isinstance(rounds.get(search_round_id), dict):
            state_projection["round_entry"] = rounds[search_round_id]
    precheck = _find_input(objects, lambda value: isinstance(value.get("route"), str))
    input_projection: dict[str, Any] = {}
    if feature is not None:
        input_projection["feature_result"] = {k: v for k, v in feature.items() if k != "_source_file"}
        input_projection.setdefault("retrieval_contract_version", feature.get("retrieval_contract_version"))
        input_projection.setdefault("feature_scope", feature.get("feature_scope"))
    if search is not None:
        input_projection["search_result"] = {k: v for k, v in search.items() if k != "_source_file"}
    if precheck is not None:
        input_projection["reply_precheck"] = {k: v for k, v in precheck.items() if k != "_source_file"}
    # Registration metadata is authoritative when a coordinator has put it on
    # the task/attempt; it is used only as a projection and never written back.
    for source in (task, context["attempt"], state):
        if not isinstance(source, dict):
            continue
        for key in ("retrieval_contract_version", "feature_scope", "recheck_mode", "route"):
            if key in source and key not in input_projection:
                input_projection[key] = source[key]
    route = input_projection.get("reply_precheck", {}).get("route") if isinstance(input_projection.get("reply_precheck"), dict) else input_projection.get("route")
    if "recheck_mode" not in input_projection and route in {"rerun_feature_compare_judge", "reuse_feature_compare_rerun_judge"}:
        input_projection["recheck_mode"] = "full" if route == "rerun_feature_compare_judge" else "judge_only"
    selector_dependencies: list[dict[str, Any]] = []
    # Reply Feature/Compare routing is selected by the reply-round precheck,
    # which is not necessarily one of this attempt's registered input_files.
    if context["reply_context"] is not None and isinstance(state.get("reply_rounds"), dict):
        round_id = task.get("reply_round_id")
        round_state = state["reply_rounds"].get(round_id) if isinstance(round_id, str) else None
        selected = round_state.get("selected_reply_precheck") if isinstance(round_state, dict) else None
        pointer = join_pointer(join_pointer("/reply_rounds", round_id or ""), "selected_reply_precheck")
        if not isinstance(selected, dict):
            raise FatalError("selector_dependency_missing", pointer)
        relative = selected.get("result_file")
        if not isinstance(relative, str):
            raise FatalError("selector_dependency_path_invalid", join_pointer(pointer, "result_file"))
        snapshot = _safe_read_relative(
            task_dir,
            relative,
            "selected reply precheck",
            join_pointer(pointer, "result_file"),
            "selector_dependency_untrusted",
        )
        registered_hash = selected.get("result_sha256")
        if not isinstance(registered_hash, str) or snapshot.digest != registered_hash:
            raise FatalError("selector_dependency_hash_mismatch", join_pointer(pointer, "result_sha256"))
        try:
            value = strict_json(snapshot.data, require_object=True)
        except Exception as exc:
            raise FatalError("selector_dependency_invalid", join_pointer(pointer, "result_file")) from exc
        input_projection["reply_precheck"] = value
        route = value.get("route")
        if route == "rerun_feature_compare_judge":
            input_projection["recheck_mode"] = "full"
        elif route == "reuse_feature_compare_rerun_judge":
            input_projection["recheck_mode"] = "judge_only"
        selector_dependencies.append(
            {
                "role": "selected_reply_precheck",
                "path": relative,
                "registered_sha256": registered_hash,
                "sha256": snapshot.digest,
                "identity": list(snapshot.identity),
                "selection": selected,
                "snapshot": snapshot,
            }
        )
    # Root Feature has one approved contract: v3 claim_only.  It is canonical
    # and does not depend on invented workflow_state fields.
    if context["agent"] == "feature" and context["reply_context"] is None:
        input_projection["retrieval_contract_version"] = 3
        input_projection["feature_scope"] = "claim_only"
    context["selector_dependencies"] = selector_dependencies
    return {"task": {"agent": context["agent"], "task_key": task_key}, "state": state_projection, "input": input_projection}


def _lookup(value: object, path: str) -> object:
    current = value
    for token in path.split("."):
        if not isinstance(current, dict) or token not in current:
            return _MISSING
        current = current[token]
    return current


_MISSING = object()


def _select_template(catalog: dict[str, Any], projection: dict[str, Any]) -> dict[str, Any]:
    matches: list[dict[str, Any]] = []
    task = projection.get("task", {})
    for entry in catalog.get("templates", []) if isinstance(catalog.get("templates"), list) else []:
        selector = entry.get("selector") if isinstance(entry, dict) else None
        if not isinstance(selector, dict) or selector.get("task_agent") != task.get("agent"):
            continue
        pattern = selector.get("task_key_regex")
        if not isinstance(pattern, str) or re.fullmatch(pattern, str(task.get("task_key", ""))) is None:
            continue
        matched = True
        for condition in selector.get("authoritative", []) if isinstance(selector.get("authoritative"), list) else []:
            if not isinstance(condition, dict):
                matched = False
                break
            current = _lookup(projection, condition.get("path", ""))
            operator = condition.get("condition")
            if operator == "present":
                matched = current is not _MISSING and current is not None
            elif operator == "absent_or_null":
                matched = current is _MISSING or current is None
            elif operator == "equals":
                matched = current is not _MISSING and current == condition.get("value")
            else:
                matched = False
            if not matched:
                break
        if matched:
            matches.append(entry)
    if len(matches) == 0:
        raise FatalError("selector_no_match", "")
    if len(matches) != 1:
        raise FatalError("selector_ambiguous", "")
    return matches[0]


def _resolve_schema(catalog: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(schema, dict):
        return {}
    defs = catalog.get("$defs", {})
    if "$ref" in schema:
        ref = schema.get("$ref")
        if not isinstance(ref, str) or not ref.startswith("#/$defs/") or not isinstance(defs, dict) or ref[8:] not in defs:
            raise FatalError("catalog_schema_invalid", "")
        base = _resolve_schema(catalog, defs[ref[8:]])
        overlay = {key: value for key, value in schema.items() if key != "$ref"}
        return _merge_schema(base, overlay, catalog)
    if "allOf" in schema:
        parts = schema.get("allOf")
        if not isinstance(parts, list):
            raise FatalError("catalog_schema_invalid", "")
        merged: dict[str, Any] = {}
        for part in parts:
            merged = _merge_schema(merged, _resolve_schema(catalog, part), catalog)
        overlay = {key: value for key, value in schema.items() if key != "allOf"}
        return _merge_schema(merged, overlay, catalog)
    return dict(schema)


def _merge_schema(base: dict[str, Any], overlay: dict[str, Any], catalog: dict[str, Any]) -> dict[str, Any]:
    result = dict(base) if isinstance(base, dict) else {}
    for key, value in overlay.items():
        if key in {"required", "optional"}:
            current = list(result.get(key, [])) if isinstance(result.get(key, []), list) else []
            if isinstance(value, list):
                for item in value:
                    if item not in current:
                        current.append(item)
            result[key] = current
        elif key == "properties":
            properties = dict(result.get("properties", {})) if isinstance(result.get("properties", {}), dict) else {}
            if isinstance(value, dict):
                for name, child in value.items():
                    properties[name] = child
            result[key] = properties
        else:
            result[key] = value
    return result


def _actual_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if type(value) is int:
        return "integer"
    if type(value) is float:
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return "unknown"


def _type_matches(value: object, expected: object) -> bool:
    types = expected if isinstance(expected, list) else [expected]
    actual = _actual_type(value)
    return "any" in types or actual in types or ("number" in types and actual == "integer")


def _schema_issues(catalog: dict[str, Any], value: object, schema: dict[str, Any], pointer: str = "") -> list[dict[str, str]]:
    schema = _resolve_schema(catalog, schema)
    issues: list[dict[str, str]] = []
    expected = schema.get("type")
    if expected is not None and not _type_matches(value, expected):
        return [issue("schema_type", pointer)]
    if "fixed" in schema and value != schema.get("fixed"):
        issues.append(issue("schema_fixed", pointer))
        return issues
    if "const" in schema and value != schema.get("const"):
        issues.append(issue("schema_const", pointer))
        return issues
    allowed = schema.get("allowed", schema.get("enum"))
    if allowed is not None and (not isinstance(allowed, list) or value not in allowed):
        issues.append(issue("schema_enum", pointer))
        return issues
    fmt = schema.get("format")
    if fmt == "sha256" and (not isinstance(value, str) or SHA256_RE.fullmatch(value) is None):
        issues.append(issue("schema_format_sha256", pointer))
        return issues
    if fmt == "yyyymmdd":
        valid = isinstance(value, str) and DATE_RE.fullmatch(value) is not None
        if valid:
            try:
                _datetime.datetime.strptime(value, "%Y%m%d")
            except ValueError:
                valid = False
        if not valid:
            issues.append(issue("schema_format_yyyymmdd", pointer))
            return issues
    actual = _actual_type(value)
    if actual == "object":
        properties = schema.get("properties", {}) if isinstance(schema.get("properties", {}), dict) else {}
        required = schema.get("required", []) if isinstance(schema.get("required", []), list) else []
        optional = schema.get("optional", []) if isinstance(schema.get("optional", []), list) else []
        allowed_names = set(properties) | set(required) | set(optional)
        for name in required:
            if name not in value:
                issues.append(issue("schema_required", join_pointer(pointer, name)))
        if schema.get("additionalProperties") is False:
            for name in value:
                if name not in allowed_names:
                    issues.append(issue("schema_additional_properties", join_pointer(pointer, name)))
        for name, child in value.items():
            if name in properties and isinstance(properties[name], dict):
                issues.extend(_schema_issues(catalog, child, properties[name], join_pointer(pointer, name)))
    elif actual == "array":
        minimum = schema.get("minItems")
        if type(minimum) is int and len(value) < minimum:
            issues.append(issue("schema_min_items", pointer))
        if "maxItems" in schema and type(schema.get("maxItems")) is int and len(value) > schema["maxItems"]:
            issues.append(issue("schema_max_items", pointer))
        if isinstance(schema.get("items"), dict):
            for index, child in enumerate(value):
                issues.extend(_schema_issues(catalog, child, schema["items"], join_pointer(pointer, index)))
    return issues


def _placeholder_issues(value: object, pointer: str = "") -> list[dict[str, str]]:
    if value == PLACEHOLDER:
        return [issue("placeholder", pointer)]
    if isinstance(value, dict):
        result: list[dict[str, str]] = []
        for key, child in value.items():
            result.extend(_placeholder_issues(child, join_pointer(pointer, key)))
        return result
    if isinstance(value, list):
        result = []
        for index, child in enumerate(value):
            result.extend(_placeholder_issues(child, join_pointer(pointer, index)))
        return result
    return []


def _business_validator(agent: str, reply_context: tuple[str, int, str | None] | None, task_dir: Path, draft: Path, task_key: str, attempt_id: str) -> list[dict[str, str]]:
    try:
        # Imported validators are allowed to report diagnostics, but the CLI's
        # stdout contract is exactly one JSON receipt.
        with contextlib.redirect_stdout(io.StringIO()):
            if reply_context is not None:
                errors = REPLY.validate_reply_recheck_attempt_draft(
                    task_dir, draft, task_key, attempt_id
                )
            else:
                validator = {
                    "feature": WORKFLOW.validate_feature_attempt_draft,
                    "screen": WORKFLOW.validate_screen_attempt_draft,
                    "compare": WORKFLOW.validate_compare_attempt_draft,
                    "judge": WORKFLOW.validate_judge_attempt_draft,
                }[agent]
                errors = validator(task_dir, draft)
                errors = WORKFLOW._hard_validation_errors(errors)
    except Exception as exc:
        raise FatalError("business_validator_error", "") from exc
    if not errors:
        return []
    return [issue("business_validation", "") for _ in errors]


def _load_catalog() -> dict[str, Any]:
    try:
        snapshot = SECURITY.read_path(CATALOG_PATH, "result template catalog")
        value = strict_json(snapshot.data, require_object=True)
    except Exception as exc:
        raise FatalError("catalog_invalid", "") from exc
    if not isinstance(value.get("templates"), list) or not isinstance(value.get("$defs"), dict):
        raise FatalError("catalog_invalid", "")
    return value


def _validate_template(catalog: dict[str, Any], entry: dict[str, Any]) -> bytes:
    relative = entry.get("path")
    if not isinstance(relative, str) or Path(relative).is_absolute() or Path(relative).name != relative:
        raise FatalError("catalog_template_path_invalid", "")
    path = TEMPLATE_DIR / relative
    try:
        snapshot = SECURITY.read_path(path, "result template")
        value = strict_json(snapshot.data, require_object=True)
    except Exception as exc:
        raise FatalError("catalog_template_invalid", "") from exc
    if _placeholder_issues(value):
        # Placeholders in the catalog sample are intentional and are required
        # for initialization; only the publish draft rejects them.
        pass
    schema = entry.get("schema")
    if not isinstance(schema, dict):
        raise FatalError("catalog_schema_invalid", "")
    if not isinstance(entry.get("id"), str) or not entry["id"]:
        raise FatalError("catalog_entry_invalid", "")
    return snapshot.data


def _history_template_prefill(
    task_dir: Path,
    state: dict[str, Any],
    context: dict[str, Any],
    template_data: bytes,
) -> bytes:
    """Inject validator-derived history facts into Compare/Judge drafts.

    The fields are added only for the explicit attempt marker.  This keeps
    ordinary and legacy templates unchanged while preventing a model from
    inventing a second receipt summary for a new history-backed chain.
    """

    if context.get("agent") not in {"compare", "judge"} or context.get("reply_context") is not None:
        return template_data
    try:
        payload = strict_json(template_data, require_object=True)
    except Exception as exc:
        raise FatalError("catalog_template_invalid", "") from exc
    if not isinstance(payload, dict):
        return template_data
    diagnostics: list[str] = []
    if context.get("agent") == "compare":
        source_key = context.get("task", {}).get("source_fetch_task_key")
        binding = WORKFLOW._selected_fetch_fulltext(
            task_dir,
            state,
            source_key,
            diagnostics,
            include_history=True,
        )
        if diagnostics:
            raise FatalError("history_prefill_invalid", "")
        metadata = binding[6] if binding is not None and len(binding) > 6 else None
        fetched = binding[0] if binding is not None else None
        strict = False
        if isinstance(fetched, dict):
            fetched_task = state.get("tasks", {}).get(fetched.get("task_key")) if isinstance(state.get("tasks"), dict) else None
            if isinstance(fetched_task, dict) and isinstance(fetched_task.get("attempts"), list):
                selected_attempt = next(
                    (
                        item for item in fetched_task["attempts"]
                        if isinstance(item, dict) and item.get("attempt_id") == fetched.get("attempt_id")
                    ),
                    None,
                )
                strict = isinstance(selected_attempt, dict) and selected_attempt.get("history_dispatch_version") == 1
        if strict and isinstance(metadata, dict):
            payload["history_metadata"] = _clone(metadata)
            payload["web_history_contract_version"] = metadata.get("web_history_contract_version")
            payload["archive_evidence"] = _clone(metadata.get("archive_evidence"))
    else:
        task_info = _parse_json_file(task_dir / "task_info.json", "task_info")
        chain = WORKFLOW.validate_selected_compare_chain(
            task_dir,
            state,
            task_info if isinstance(task_info, dict) else {},
            diagnostics,
        )
        if diagnostics:
            raise FatalError("history_prefill_invalid", "")
        records = chain[3] if chain is not None else []
        groups = WORKFLOW.selected_compare_document_groups(task_dir, state, records, diagnostics)
        if diagnostics:
            raise FatalError("compare_identity_prefill_invalid", "")
        # These are provenance fields, never a choice between competing
        # analyses. The Judge fills each repeated-document resolution.
        payload["compare_result_files"] = [path for _compare, path, _digest in records]
        payload["compare_result_sha256s"] = [digest for _compare, _path, digest in records]
        payload["compare_document_groups"] = _clone(groups)
        payload["compare_identity_resolutions"] = []
        evidence: list[dict[str, Any]] = []
        for compare, compare_path, _compare_sha in records:
            metadata = compare.get("history_metadata") if isinstance(compare, dict) else None
            if isinstance(metadata, dict):
                evidence.append({
                    "compare_result_file": compare_path,
                    "history_metadata": _clone(metadata),
                })
        if evidence:
            payload["historical_evidence"] = evidence
    return _json_bytes(payload)


def _input_inventory(context: dict[str, Any]) -> dict[str, Any]:
    """Describe the already pinned inputs without putting their bodies in context."""
    files = [
        {"path": item["path"], "sha256": item["sha256"], "bytes": len(item["snapshot"].data)}
        for item in context["input_snapshots"]
    ]
    return {
        "files": files,
        "total_bytes": sum(item["bytes"] for item in files),
        "content_included": False,
        "context_fit_assessed": False,
    }


def _mechanical_template_prefill(task_dir: Path, context: dict[str, Any], template_data: bytes) -> bytes:
    """Fill root identity/digests only; leave every analytical field to the agent.

    Sources are exclusively the registered input snapshots, never filesystem
    discovery or previous results. Ambiguous legacy metadata stays unfilled.
    Existing publish validation remains authoritative for selected bindings.
    """
    if context["reply_context"] is not None or context["agent"] not in {"feature", "compare", "judge"}:
        return template_data
    payload = strict_json(template_data, require_object=True)
    values: dict[str, Any] = {
        "task_key": context["task_key"], "attempt_id": context["attempt_id"],
    }
    objects = dict(_input_objects(task_dir, context))
    inputs = {item["path"]: item for item in context["input_snapshots"]}

    def source(field: str, predicate: Callable[[dict[str, Any]], bool]) -> str | None:
        # An explicit registration is never silently replaced by another file.
        for registration in (context["attempt"], context["task"]):
            if field in registration:
                path = registration[field]
                value = objects.get(path) if isinstance(path, str) else None
                return path if isinstance(value, dict) and predicate(value) else None
        candidates = [path for path, value in objects.items() if isinstance(value, dict) and predicate(value)]
        return candidates[0] if len(candidates) == 1 else None

    info_path = source("task_info_file", lambda value: isinstance(value.get("claims"), list))
    if info_path is not None:
        info = objects[info_path]
        values.update(
            task_info_file=info_path,
            task_info_sha256=inputs[info_path]["sha256"],
            claims_sha256=_sha256(json.dumps(info["claims"], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")),
        )
        for field in ("task_id", "publication_number", "prior_art_cutoff_date"):
            if field in info:
                values[field] = info[field]
    feature_path = source("feature_result_file", lambda value: isinstance(value.get("atomic_features"), list))
    if feature_path is not None:
        values.update(feature_result_file=feature_path, feature_result_sha256=inputs[feature_path]["sha256"])
    if context["agent"] == "compare":
        values["a_result_file"] = context["output_rel"]
        path = context["attempt"].get("selected_fulltext_file")
        if isinstance(path, str) and path in inputs:
            values.update(selected_fulltext_file=path, selected_fulltext_sha256=inputs[path]["sha256"])
        if "doc_id" in context["task"]:
            values["doc_id"] = context["task"]["doc_id"]
    for field, value in values.items():
        if payload.get(field) == PLACEHOLDER:
            payload[field] = value
    return _json_bytes(payload)


def _clone(value: object) -> object:
    return json.loads(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _public_file_records(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"path": item["path"], "sha256": item["sha256"], "identity": list(item["identity"])}
        for item in items
    ]


def _public_dependency_records(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "role": item["role"],
            "path": item["path"],
            "registered_sha256": item["registered_sha256"],
            "sha256": item["sha256"],
            "identity": list(item["identity"]),
            "selection": _clone(item["selection"]),
        }
        for item in items
    ]


def _selector_signature(entry: dict[str, Any], projection: dict[str, Any]) -> dict[str, Any]:
    values: list[dict[str, Any]] = []
    selector = entry.get("selector")
    conditions = selector.get("authoritative", []) if isinstance(selector, dict) else []
    for condition in conditions if isinstance(conditions, list) else []:
        path = condition.get("path") if isinstance(condition, dict) else None
        current = _lookup(projection, path) if isinstance(path, str) else _MISSING
        record: dict[str, Any] = {"path": path, "present": current is not _MISSING}
        if current is not _MISSING:
            record["value"] = _clone(current)
        values.append(record)
    return {"template_id": entry.get("id"), "values": values}


def _selected_source_bindings(state: dict[str, Any], paths: set[str]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return result
    for key in sorted(tasks):
        task = tasks.get(key)
        attempts = task.get("attempts") if isinstance(task, dict) else None
        if not isinstance(attempts, list):
            continue
        matched = [item for item in attempts if isinstance(item, dict) and item.get("output_file") in paths]
        if matched:
            result.append({
                "task_key": key,
                "agent": task.get("agent"),
                "reply_round_id": task.get("reply_round_id"),
                "status": task.get("status"),
                "selected_attempt": task.get("selected_attempt"),
                "attempts": _clone(matched),
            })
    return result


def _relevant_binding(state: dict[str, Any], context: dict[str, Any], entry: dict[str, Any], projection: dict[str, Any]) -> dict[str, Any]:
    dependencies = _public_dependency_records(context.get("selector_dependencies", []))
    paths = set(context["input_files"])
    paths.update(item["path"] for item in dependencies)
    return {
        "task_key": context["task_key"],
        "attempt_id": context["attempt_id"],
        "agent": context["agent"],
        "runtime_binding": {
            "runtime_task_id": context["runtime_task_id"],
            "runtime_generation": context["runtime_generation"],
        },
        "attempt_dir": context["attempt_dir_rel"],
        "attempt_dir_identity": list(context["attempt_identity"]),
        "output_file": context["output_rel"],
        "draft_file": context["draft_rel"],
        "attempt_index": context["attempt_index"],
        "task_registration": _clone(context["task"]),
        "attempt_registration": _clone(context["attempt"]),
        "running_marker": _clone(context["marker"]),
        "input_files": _public_file_records(context["input_snapshots"]),
        "selector_dependencies": dependencies,
        "selector": _selector_signature(entry, projection),
        "selected_sources": _selected_source_bindings(state, paths),
    }


def _initial_tracking(binding: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": "codex-agent-result-preflight-state",
        "version": 1,
        "task_key": binding["task_key"],
        "attempt_id": binding["attempt_id"],
        "template_id": binding["selector"]["template_id"],
        "input_files": binding["input_files"],
        "selector_dependencies": binding["selector_dependencies"],
        "draft_file": binding["draft_file"],
        "output_file": binding["output_file"],
        "init_snapshot": binding,
        "baseline_sha256": None,
        "seen_hashes": [],
        "repair_count": 0,
        "terminal": None,
        "publish_sha256": None,
    }


def _repair_limit(tracking: dict[str, Any]) -> int:
    binding = tracking.get("init_snapshot")
    attempt = binding.get("attempt_registration") if isinstance(binding, dict) else None
    if isinstance(attempt, dict) and attempt.get("contract_version") == 7:
        limit = attempt.get("repair_limit", 3)
        if type(limit) is not int or limit < 1:
            raise FatalError("tracking_invalid", "/init_snapshot/attempt_registration/repair_limit")
        return limit
    return 3


def _validate_tracking(tracking: object) -> dict[str, Any]:
    if not isinstance(tracking, dict):
        raise FatalError("tracking_invalid", "")
    if tracking.get("schema") != "codex-agent-result-preflight-state" or tracking.get("version") != 1:
        raise FatalError("tracking_invalid", "")
    init = tracking.get("init_snapshot")
    if not isinstance(init, dict):
        raise FatalError("tracking_snapshot_mismatch", "/init_snapshot")
    mirrors = {
        "task_key": init.get("task_key"),
        "attempt_id": init.get("attempt_id"),
        "template_id": _lookup(init, "selector.template_id"),
        "input_files": init.get("input_files"),
        "selector_dependencies": init.get("selector_dependencies"),
        "draft_file": init.get("draft_file"),
        "output_file": init.get("output_file"),
    }
    for name, value in mirrors.items():
        if tracking.get(name) != value:
            raise FatalError("tracking_snapshot_mismatch", join_pointer("/init_snapshot", name))
    seen = tracking.get("seen_hashes")
    count = tracking.get("repair_count")
    if not isinstance(seen, list) or any(not isinstance(item, str) or SHA256_RE.fullmatch(item) is None for item in seen) or len(set(seen)) != len(seen):
        raise FatalError("tracking_invalid", "/seen_hashes")
    repair_limit = _repair_limit(tracking)
    if type(count) is not int or count < 0 or count > repair_limit or count != max(0, len(seen) - 1):
        raise FatalError("tracking_invalid", "/repair_count")
    baseline = tracking.get("baseline_sha256")
    if (seen and baseline != seen[0]) or (not seen and baseline is not None):
        raise FatalError("tracking_invalid", "/baseline_sha256")
    terminal = tracking.get("terminal")
    if terminal not in {None, "publishing", "published", "repair_exhausted"}:
        raise FatalError("tracking_invalid", "/terminal")
    publish_hash = tracking.get("publish_sha256")
    if terminal in {"publishing", "published"}:
        if not isinstance(publish_hash, str) or SHA256_RE.fullmatch(publish_hash) is None:
            raise FatalError("tracking_invalid", "/publish_sha256")
    elif publish_hash is not None:
        raise FatalError("tracking_invalid", "/publish_sha256")
    if terminal == "repair_exhausted" and count != repair_limit:
        raise FatalError("tracking_invalid", "/terminal")
    return tracking


def _read_tracking(context: dict[str, Any]):
    try:
        snapshot = _read_attempt_leaf(context, TRACKING_NAME, "preflight tracking", "/tracking_file", "tracking_untrusted")
        value = strict_json(snapshot.data, require_object=True)
    except DuplicateJSONKey as exc:
        raise FatalError("tracking_duplicate_key", "") from exc
    except UnicodeError as exc:
        raise FatalError("tracking_non_utf8", "") from exc
    except FatalError:
        raise
    except (InvalidJSONConstant, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise FatalError("tracking_invalid", "") from exc
    return snapshot, value


def _new_temp(parent_fd: int) -> tuple[int, str]:
    for _ in range(32):
        name = f".{TRACKING_NAME}.{secrets.token_hex(12)}.tmp"
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0), 0o600, dir_fd=parent_fd)
            return fd, name
        except FileExistsError:
            continue
    raise OSError("cannot allocate tracking temporary")


def _tracking_snapshot_matches(current: Any, expected: Any) -> bool:
    return (
        current.identity == expected.identity
        and current.digest == expected.digest
        and current.data == expected.data
    )


def _tracking_swapped_snapshot_matches(current: Any, expected: Any) -> bool:
    # renameatx_np may itself advance ctime on the exchanged inode.  The full
    # identity is checked immediately before the atomic exchange; afterward,
    # compare every identity component unaffected by the rename plus bytes.
    current_identity = tuple(current.identity)
    expected_identity = tuple(expected.identity)
    return (
        current_identity[:4] + current_identity[5:]
        == expected_identity[:4] + expected_identity[5:]
        and current.digest == expected.digest
        and current.data == expected.data
    )


def _darwin_rename_swap(directory_fd: int, left: str, right: str) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        function = ctypes.CDLL(None, use_errno=True).renameatx_np
    except AttributeError:
        return False
    function.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    function.restype = ctypes.c_int
    result = function(
        directory_fd,
        os.fsencode(left),
        directory_fd,
        os.fsencode(right),
        0x00000002,  # RENAME_SWAP
    )
    if result == 0:
        return True
    error = ctypes.get_errno()
    if error in {errno.ENOSYS, errno.EINVAL, getattr(errno, "ENOTSUP", errno.EINVAL)}:
        return False
    raise OSError(error, os.strerror(error))


def _tracking_exchange(context: dict[str, Any], temporary: str, expected: Any) -> None:
    directory_fd = context["attempt_fd"]
    current = _read_attempt_leaf(
        context,
        TRACKING_NAME,
        "preflight tracking",
        "/tracking_file",
        "tracking_changed",
    )
    if not _tracking_snapshot_matches(current, expected):
        raise FatalError("tracking_changed", "/tracking_file")
    if _darwin_rename_swap(directory_fd, temporary, TRACKING_NAME):
        matches = False
        try:
            swapped_out = _read_attempt_leaf(
                context,
                temporary,
                "swapped preflight tracking",
                "/tracking_file",
                "tracking_changed",
            )
            matches = _tracking_swapped_snapshot_matches(swapped_out, expected)
        finally:
            if not matches:
                if not _darwin_rename_swap(directory_fd, temporary, TRACKING_NAME):
                    raise FatalError("tracking_update_failed", "/tracking_file")
        if not matches:
            raise FatalError("tracking_changed", "/tracking_file")
        return
    # Cooperative fallback: all helper writers hold the workflow-state lock.
    # Recheck through the held directory immediately before descriptor-bound
    # replacement; a changed leaf is never accepted as the expected state.
    os.replace(
        temporary,
        TRACKING_NAME,
        src_dir_fd=directory_fd,
        dst_dir_fd=directory_fd,
    )


def _atomic_tracking_replace(context: dict[str, Any], data: bytes, expected: Any) -> None:
    directory_fd = context["attempt_fd"]
    temporary: str | None = None
    try:
        current = _read_attempt_leaf(
            context,
            TRACKING_NAME,
            "preflight tracking",
            "/tracking_file",
            "tracking_changed",
        )
        if not _tracking_snapshot_matches(current, expected):
            raise FatalError("tracking_changed", "/tracking_file")
        fd, temporary = _new_temp(directory_fd)
        try:
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        _tracking_exchange(context, temporary, expected)
        os.fsync(directory_fd)
    except FatalError:
        raise
    except Exception as exc:
        raise FatalError("tracking_update_failed", "/tracking_file") from exc
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except FileNotFoundError:
                pass


def _write_tracking_initial(path: Path, data: bytes) -> None:
    try:
        SECURITY.install_bytes(path, data, allow_existing_same=False, label="preflight tracking")
    except FileExistsError as exc:
        raise FatalError("preflight_collision", "/tracking_file") from exc
    except Exception as exc:
        raise FatalError("tracking_create_failed", "/tracking_file") from exc


def _compare_binding(expected: dict[str, Any], current: dict[str, Any]) -> None:
    for name, code, pointer in (
        ("task_key", "task_binding_drift", "/task_key"),
        ("attempt_id", "attempt_binding_drift", "/attempt_id"),
        ("agent", "attempt_agent_mismatch", "/agent"),
        ("runtime_binding", "runtime_binding_mismatch", "/runtime_binding"),
        ("attempt_dir", "attempt_dir_drift", "/attempt_dir"),
        ("attempt_dir_identity", "attempt_dir_drift", "/attempt_dir"),
        ("output_file", "output_path_drift", "/output_file"),
        ("draft_file", "draft_path_drift", "/draft_file"),
        ("attempt_index", "attempt_binding_drift", "/attempt"),
    ):
        if expected.get(name) != current.get(name):
            raise FatalError(code, pointer)
    expected_inputs = expected.get("input_files")
    current_inputs = current.get("input_files")
    if not isinstance(expected_inputs, list) or not isinstance(current_inputs, list) or len(expected_inputs) != len(current_inputs):
        raise FatalError("input_path_drift", "/input_files")
    for index, (before, after) in enumerate(zip(expected_inputs, current_inputs)):
        pointer = join_pointer("/input_files", index)
        if before.get("path") != after.get("path"):
            raise FatalError("input_path_drift", pointer)
        if before.get("sha256") != after.get("sha256"):
            raise FatalError("input_hash_drift", pointer)
        if before.get("identity") != after.get("identity"):
            raise FatalError("input_identity_drift", pointer)
    expected_deps = expected.get("selector_dependencies")
    current_deps = current.get("selector_dependencies")
    if not isinstance(expected_deps, list) or not isinstance(current_deps, list) or len(expected_deps) != len(current_deps):
        raise FatalError("selector_dependency_drift", "/selector_dependencies")
    for index, (before, after) in enumerate(zip(expected_deps, current_deps)):
        pointer = join_pointer("/selector_dependencies", index)
        if before.get("path") != after.get("path"):
            raise FatalError("selector_dependency_path_drift", pointer)
        if before.get("sha256") != after.get("sha256"):
            raise FatalError("selector_dependency_hash_drift", pointer)
        if before.get("identity") != after.get("identity"):
            raise FatalError("selector_dependency_identity_drift", pointer)
        if before != after:
            raise FatalError("selector_dependency_drift", pointer)
    if expected.get("selector") != current.get("selector"):
        raise FatalError("selector_drift", "/selector")
    if expected.get("selected_sources") != current.get("selected_sources"):
        raise FatalError("selected_input_drift", "/selected")
    task_pointer = join_pointer("/tasks", expected.get("task_key", ""))
    before_task = expected.get("task_registration")
    after_task = current.get("task_registration")
    if isinstance(before_task, dict) and isinstance(after_task, dict):
        if before_task.get("status") != after_task.get("status"):
            raise FatalError("task_status_drift", join_pointer(task_pointer, "status"))
        if before_task.get("selected_attempt") != after_task.get("selected_attempt"):
            raise FatalError("task_selection_drift", join_pointer(task_pointer, "selected_attempt"))
    if before_task != after_task:
        raise FatalError("task_binding_drift", task_pointer)
    if expected.get("attempt_registration") != current.get("attempt_registration"):
        raise FatalError("attempt_binding_drift", join_pointer(task_pointer, "attempts"))
    if expected.get("running_marker") != current.get("running_marker"):
        raise FatalError("running_marker_mismatch", "/running_tasks")


def _verify_runtime_snapshots(before: dict[str, Any], after: dict[str, Any]) -> None:
    for index, (left, right) in enumerate(zip(before["input_snapshots"], after["input_snapshots"])):
        if left["snapshot"].data != right["snapshot"].data:
            raise FatalError("input_hash_drift", join_pointer("/input_files", index))
    left_deps = before.get("selector_dependencies", [])
    right_deps = after.get("selector_dependencies", [])
    for index, (left, right) in enumerate(zip(left_deps, right_deps)):
        if left["snapshot"].data != right["snapshot"].data:
            raise FatalError("selector_dependency_hash_drift", join_pointer("/selector_dependencies", index))


def _publish_validation(catalog: dict[str, Any], entry: dict[str, Any], task_dir: Path, context: dict[str, Any], draft_snapshot: Any) -> None:
    try:
        value = strict_json(draft_snapshot.data, require_object=True)
    except DuplicateJSONKey as exc:
        raise DraftInvalid([issue("draft_duplicate_key", "")]) from exc
    except UnicodeError as exc:
        raise DraftInvalid([issue("draft_non_utf8", "")]) from exc
    except (InvalidJSONConstant, json.JSONDecodeError) as exc:
        raise DraftInvalid([issue("draft_invalid_json", "")]) from exc
    except TypeError as exc:
        raise DraftInvalid([issue("draft_not_object", "")]) from exc
    placeholders = _placeholder_issues(value)
    if placeholders:
        raise DraftInvalid(placeholders)
    schema = entry.get("schema")
    if not isinstance(schema, dict):
        raise FatalError("catalog_schema_invalid", "")
    schema_errors = _schema_issues(catalog, value, schema)
    if schema_errors:
        raise DraftInvalid(schema_errors)
    business_errors = _business_validator(
        context["agent"],
        context["reply_context"],
        task_dir,
        context["draft_path"],
        context["task_key"],
        context["attempt_id"],
    )
    if business_errors:
        raise DraftInvalid(business_errors)


def _init(task_dir: Path, task_key: str, attempt_id: str) -> dict[str, Any]:
    state_path, state_value, context = _init_binding(task_dir, task_key, attempt_id)
    try:
        if context["reply_context"] is not None:
            stage, notice_round, doc_id = context["reply_context"]
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    REPLY_START.verify_attempt(state_path, stage, notice_round, attempt_id, doc_id=doc_id)
            except Exception as exc:
                raise FatalError("reply_verify_failed", "") from exc
        catalog = _load_catalog()
        projection = _projection(task_dir, state_value, context)
        entry = _select_template(catalog, projection)
        template_data = _validate_template(catalog, entry)
        template_data = _mechanical_template_prefill(task_dir, context, template_data)
        template_data = _history_template_prefill(
            task_dir,
            state_value,
            context,
            template_data,
        )
        initial_binding = _relevant_binding(state_value, context, entry, projection)

        def commit(payload: bytes, _mode: int) -> None:
            _path, current_state = _read_state_payload(task_dir, payload)
            current: dict[str, Any] | None = None
            try:
                current = _binding(task_dir, current_state, task_key, attempt_id, phase="init")
                current_projection = _projection(task_dir, current_state, current)
                current_entry = _select_template(catalog, current_projection)
                current_binding = _relevant_binding(current_state, current, current_entry, current_projection)
                _compare_binding(initial_binding, current_binding)
                _verify_runtime_snapshots(context, current)
                _verify_attempt_directory(task_dir, context)
                try:
                    _install_attempt_leaf(context, DRAFT_NAME, template_data)
                except FileExistsError as exc:
                    raise FatalError("preflight_collision", "/draft_file") from exc
                tracking = _initial_tracking(current_binding)
                try:
                    _install_attempt_leaf(context, TRACKING_NAME, _json_bytes(tracking))
                except FileExistsError as exc:
                    try:
                        _unlink_attempt_leaf(context, DRAFT_NAME)
                    except Exception:
                        pass
                    raise FatalError("preflight_collision", "/tracking_file") from exc
                except Exception as exc:
                    try:
                        _unlink_attempt_leaf(context, DRAFT_NAME)
                    except Exception:
                        pass
                    raise FatalError("tracking_create_failed", "/tracking_file") from exc
            finally:
                _close_context(current)

        _with_recovered_state(state_path, commit)
        return {
            "status": "initialized",
            "task_key": task_key,
            "attempt_id": attempt_id,
            "template_id": entry.get("id"),
            "draft_file": context["draft_rel"],
            "output_file": context["output_rel"],
            "input_inventory": _input_inventory(context),
            "issues": [],
        }
    finally:
        _close_context(context)


def _receipt(context: dict[str, Any], template_id: str, status: str, issues: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "status": status,
        "task_key": context["task_key"],
        "attempt_id": context["attempt_id"],
        "template_id": template_id,
        "draft_file": context["draft_rel"],
        "output_file": context["output_rel"],
        "issues": issues,
    }


def _published_receipt(context: dict[str, Any], template_id: str, snapshot: Any) -> dict[str, Any]:
    receipt = _receipt(context, template_id, "published", [])
    receipt.update(result_sha256=snapshot.digest, result_bytes=len(snapshot.data))
    return receipt


def _prepare_publish(task_dir: Path, task_key: str, attempt_id: str) -> dict[str, Any]:
    state_path, _snapshot, state_value = _state_snapshot(task_dir)
    context: dict[str, Any] | None = None
    try:
        context = _binding(task_dir, state_value, task_key, attempt_id, phase="publish")
        if context["reply_context"] is not None:
            stage, notice_round, doc_id = context["reply_context"]
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    REPLY_START.verify_attempt(state_path, stage, notice_round, attempt_id, doc_id=doc_id)
            except Exception as exc:
                raise FatalError("reply_verify_failed", "") from exc
        catalog = _load_catalog()
        projection = _projection(task_dir, state_value, context)
        entry = _select_template(catalog, projection)
        binding = _relevant_binding(state_value, context, entry, projection)
        tracking_snapshot, tracking = _read_tracking(context)
        _validate_tracking(tracking)
        _compare_binding(tracking["init_snapshot"], binding)
        draft_snapshot = _read_attempt_leaf(context, DRAFT_NAME, "preflight draft", "/draft_file", "draft_untrusted")
        _capture_validation_directory_guard(context)
        output_info = _leaf_stat(context["attempt_fd"], "result.json")
        recover = False
        prepared_output_snapshot = None
        if output_info is not None:
            output_snapshot = _read_attempt_leaf(context, "result.json", "official result", "/output_file", "output_untrusted")
            if tracking.get("terminal") == "publishing" and output_snapshot.digest == tracking.get("publish_sha256"):
                if draft_snapshot.digest != output_snapshot.digest or draft_snapshot.data != output_snapshot.data:
                    raise FatalError("draft_changed", "/draft_file")
                recover = True
                prepared_output_snapshot = output_snapshot
            else:
                raise FatalError("output_collision", "/output_file")
        validation_issues: list[dict[str, str]] | None = None
        if not recover and tracking.get("terminal") != "repair_exhausted":
            if tracking.get("terminal") == "publishing" and tracking.get("publish_sha256") != draft_snapshot.digest:
                raise FatalError("tracking_terminal", "/terminal")
            try:
                _publish_validation(catalog, entry, task_dir, context, draft_snapshot)
            except DraftInvalid as invalid:
                validation_issues = invalid.issues
        return {
            "state_path": state_path,
            "context": context,
            "catalog": catalog,
            "entry": entry,
            "binding": binding,
            "tracking_snapshot": tracking_snapshot,
            "tracking": tracking,
            "draft_snapshot": draft_snapshot,
            "validation_issues": validation_issues,
            "recover": recover,
            "output_snapshot": prepared_output_snapshot,
        }
    except Exception:
        _close_context(context)
        raise


def _locked_publish(task_dir: Path, prepared: dict[str, Any], state_payload: bytes) -> dict[str, Any]:
    context = prepared["context"]
    _path, state_value = _read_state_payload(task_dir, state_payload)
    current: dict[str, Any] | None = None
    try:
        current = _binding(task_dir, state_value, context["task_key"], context["attempt_id"], phase="publish")
        projection = _projection(task_dir, state_value, current)
        entry = _select_template(prepared["catalog"], projection)
        binding = _relevant_binding(state_value, current, entry, projection)
        _compare_binding(prepared["tracking"]["init_snapshot"], binding)
        _compare_binding(prepared["binding"], binding)
        _verify_runtime_snapshots(context, current)
        _verify_attempt_directory(task_dir, context)
        tracking_snapshot, tracking = _read_tracking(context)
        if (
            tracking_snapshot.identity != prepared["tracking_snapshot"].identity
            or tracking_snapshot.digest != prepared["tracking_snapshot"].digest
            or tracking_snapshot.data != prepared["tracking_snapshot"].data
        ):
            raise FatalError("tracking_changed", "/tracking_file")
        _validate_tracking(tracking)
        draft_snapshot = _read_attempt_leaf(context, DRAFT_NAME, "preflight draft", "/draft_file", "draft_untrusted")
        expected_draft = prepared["draft_snapshot"]
        if draft_snapshot.identity != expected_draft.identity or draft_snapshot.digest != expected_draft.digest or draft_snapshot.data != expected_draft.data:
            raise FatalError("draft_changed", "/draft_file")
        template_id = entry.get("id")
        if tracking.get("terminal") == "repair_exhausted":
            return _receipt(context, template_id, "repair_exhausted", [issue("repair_exhausted", "")])
        output_info = _leaf_stat(context["attempt_fd"], "result.json")
        if output_info is not None:
            output_snapshot = _read_attempt_leaf(context, "result.json", "official result", "/output_file", "output_untrusted")
            prepared_output = prepared.get("output_snapshot")
            if (
                prepared.get("recover")
                and prepared_output is not None
                and tracking.get("terminal") == "publishing"
                and output_snapshot.identity == prepared_output.identity
                and output_snapshot.digest == prepared_output.digest == tracking.get("publish_sha256")
                and output_snapshot.data == prepared_output.data
            ):
                if draft_snapshot.digest != output_snapshot.digest or draft_snapshot.data != output_snapshot.data:
                    raise FatalError("draft_changed", "/draft_file")
                return _published_receipt(context, template_id, output_snapshot)
            raise FatalError("output_collision", "/output_file")
        _verify_validation_directory_guard(task_dir, context)
        invalid = prepared.get("validation_issues")
        if invalid is not None:
            if tracking.get("terminal") in {"publishing", "published"}:
                raise FatalError("tracking_terminal", "/terminal")
            updated = dict(tracking)
            seen = list(updated["seen_hashes"])
            draft_hash = draft_snapshot.digest
            if not seen:
                updated["baseline_sha256"] = draft_hash
                seen.append(draft_hash)
            elif draft_hash not in seen:
                seen.append(draft_hash)
                updated["repair_count"] += 1
            updated["seen_hashes"] = seen
            status = "repair_required"
            if updated["repair_count"] >= _repair_limit(updated):
                updated["terminal"] = "repair_exhausted"
                status = "repair_exhausted"
            _verify_attempt_directory(task_dir, context)
            _atomic_tracking_replace(context, _json_bytes(updated), tracking_snapshot)
            return _receipt(context, template_id, status, invalid)
        if tracking.get("terminal") is None:
            staged = dict(tracking)
            staged["terminal"] = "publishing"
            staged["publish_sha256"] = draft_snapshot.digest
            _verify_attempt_directory(task_dir, context)
            _atomic_tracking_replace(context, _json_bytes(staged), tracking_snapshot)
        elif tracking.get("terminal") == "publishing":
            if tracking.get("publish_sha256") != draft_snapshot.digest:
                raise FatalError("tracking_terminal", "/terminal")
        else:
            raise FatalError("tracking_terminal", "/terminal")
        # No fallible tracking operation follows the immutable installation.
        _verify_runtime_snapshots(context, current)
        _verify_attempt_directory(task_dir, context)
        final_draft = _read_attempt_leaf(context, DRAFT_NAME, "preflight draft", "/draft_file", "draft_untrusted")
        if final_draft.identity != expected_draft.identity or final_draft.digest != expected_draft.digest or final_draft.data != expected_draft.data:
            raise FatalError("draft_changed", "/draft_file")
        try:
            _install_attempt_leaf(context, "result.json", expected_draft.data)
        except FileExistsError as exc:
            raise FatalError("output_collision", "/output_file") from exc
        except Exception as exc:
            raise FatalError("publish_failed", "/output_file") from exc
        return _published_receipt(context, template_id, expected_draft)
    finally:
        _close_context(current)


def _publish(task_dir: Path, task_key: str, attempt_id: str) -> dict[str, Any]:
    prepared = _prepare_publish(task_dir, task_key, attempt_id)
    try:
        callback_started = False

        def callback(payload: bytes, _mode: int) -> dict[str, Any]:
            nonlocal callback_started
            callback_started = True
            return _locked_publish(task_dir, prepared, payload)

        try:
            return _with_recovered_state(prepared["state_path"], callback)
        except FatalError:
            raise
        except Exception as exc:
            if not callback_started:
                raise FatalError("state_untrusted", "/workflow_state.json") from exc
            raise
    finally:
        _close_context(prepared.get("context"))


def verify_published_result(task_dir: Path, task_key: str, attempt_id: str) -> dict[str, Any]:
    """Verify an existing official JSON was installed by the catalog publisher.

    The publisher deliberately leaves its durable tracking at ``publishing``
    after the no-replace installation.  Matching the frozen draft, publish
    hash, selected catalog binding, and official bytes distinguishes that
    state from a writer that created result.json directly.
    """
    _path, _snapshot, state_value = _state_snapshot(task_dir)
    context: dict[str, Any] | None = None
    try:
        context = _binding(task_dir, state_value, task_key, attempt_id, phase="publish")
        catalog = _load_catalog()
        projection = _projection(task_dir, state_value, context)
        entry = _select_template(catalog, projection)
        binding = _relevant_binding(state_value, context, entry, projection)
        _tracking_snapshot, tracking = _read_tracking(context)
        _validate_tracking(tracking)
        _compare_binding(tracking["init_snapshot"], binding)
        if tracking.get("terminal") not in {"publishing", "published"}:
            raise FatalError("not_published", "/terminal")
        draft = _read_attempt_leaf(context, DRAFT_NAME, "preflight draft", "/draft_file", "draft_untrusted")
        output = _read_attempt_leaf(context, "result.json", "official result", "/output_file", "output_untrusted")
        if output.digest != tracking.get("publish_sha256") or output.digest != draft.digest or output.data != draft.data:
            raise FatalError("publish_hash_mismatch", "/output_file")
        # The business draft validator intentionally refuses a pre-existing
        # official output during publication.  At acceptance the official
        # output is expected; recheck its schema here, while the coordinator
        # runs the role business validator against the installed bytes.
        value = strict_json(draft.data, require_object=True)
        schema = entry.get("schema")
        if not isinstance(schema, dict):
            raise FatalError("catalog_schema_invalid", "")
        schema_errors = _schema_issues(catalog, value, schema)
        if schema_errors:
            raise DraftInvalid(schema_errors)
        return _published_receipt(context, entry.get("id"), output)
    finally:
        _close_context(context)


def _receipt_error(task_key: str | None, attempt_id: str | None, exc: Exception) -> dict[str, Any]:
    if isinstance(exc, FatalError):
        code, pointer = exc.code, exc.pointer
    else:
        code, pointer = "fatal", ""
    return {"status": "fatal", "task_key": task_key, "attempt_id": attempt_id, "issues": [issue(code, pointer)]}


def main(argv: list[str] | None = None) -> int:
    parser = ReceiptArgumentParser()
    parser.add_argument("--task", required=True, type=Path)
    parser.add_argument("--task-key", required=True)
    parser.add_argument("--attempt-id", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--init", action="store_true")
    mode.add_argument("--publish", action="store_true")
    try:
        args = parser.parse_args(argv)
        task_dir = _as_absolute_task(args.task)
        if args.init:
            receipt = _init(task_dir, args.task_key, args.attempt_id)
        else:
            receipt = _publish(task_dir, args.task_key, args.attempt_id)
    except SystemExit:
        raise
    except Exception as exc:
        receipt = _receipt_error(getattr(locals().get("args", None), "task_key", None), getattr(locals().get("args", None), "attempt_id", None), exc)
    print(json.dumps(receipt, ensure_ascii=False, separators=(",", ":")))
    return 0 if receipt.get("status") in {"initialized", "published"} else 1


if __name__ == "__main__":
    raise SystemExit(main())


# Small public aliases make the pure projection/schema pieces directly
# testable without expanding the CLI surface.
build_authoritative_projection = _projection
select_catalog_template = _select_template
validate_catalog_schema = _schema_issues
