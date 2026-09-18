#!/usr/bin/env python3
"""Read-only proof for the narrow Paper provenance-rejection transaction.

This module deliberately accepts only the historical Paper ledger without the
service-capture marker.  The newer capture protocol has its own receipt
contract and must not be retroactively interpreted by this repair path.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import stat
from pathlib import Path
from typing import Any


_SECURITY_SPEC = importlib.util.spec_from_file_location(
    "paper_provenance_reply_security",
    Path(__file__).with_name("reply_security.py"),
)
assert _SECURITY_SPEC and _SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(_SECURITY_SPEC)
_SECURITY_SPEC.loader.exec_module(SECURITY)


PROVENANCE_REJECTION_SCHEMA = "paper-provenance-rejection-v1"
PROVENANCE_REASON = "paper_native_provider_payload_mismatch"
PAPER_LEDGER_SCHEMA = "paper-aminer-call-ledger-v1"
PAPER_RECORD_SCHEMA = "paper-aminer-call-record-v1"
PAPER_LEDGER_VERSION = 1
TOOL_TO_API = {
    "mcp__aminer_mcp__search_papers": "paper_qa_search",
    "mcp__aminer_mcp__search_papers_pro": "paper_search_pro",
    "mcp__aminer_mcp__search_papers_by_title": "paper_search_free",
    "mcp__aminer_mcp__get_paper_info": "paper_info",
}
MCP_NAME_TO_TOOL = {
    name.rsplit("__", 1)[-1]: name for name in TOOL_TO_API
}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MISSING = object()


class ProvenanceError(ValueError):
    """The explicit evidence is not sufficient for a safe rejection."""


def _strict_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ProvenanceError(f"duplicate JSON key {key!r}")
        value[key] = item
    return value


def _strict_json(data: bytes | str, label: str) -> Any:
    try:
        return json.loads(data, object_pairs_hook=_strict_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError, ProvenanceError) as exc:
        raise ProvenanceError(f"{label} is not strict JSON") from exc


def _stable_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _sha_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha_json(value: Any) -> str:
    return _sha_bytes(_stable_json(value))


def _validate_sha(value: object, label: str) -> str:
    if not isinstance(value, str) or SHA256_RE.fullmatch(value) is None:
        raise ProvenanceError(f"{label} must be a lowercase SHA-256")
    return value


def _safe_relative(root: Path, value: object, label: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ProvenanceError(f"{label} must be a non-empty relative path")
    try:
        return SECURITY.lexical_path(root, value)
    except SECURITY.SecurityError as exc:
        raise ProvenanceError(f"{label} is not a safe relative path") from exc


def _read_relative(root: Path, value: object, label: str) -> tuple[bytes, str, Path]:
    try:
        snapshot = SECURITY.read_relative(root, value, label)
    except SECURITY.SecurityError as exc:
        raise ProvenanceError(f"{label} cannot be read safely") from exc
    return snapshot.data, snapshot.digest, snapshot.path


def _read_unique_absolute(path_value: object, label: str, *, outside: Path) -> tuple[bytes, str, Path]:
    if not isinstance(path_value, str) or not path_value:
        raise ProvenanceError(f"{label} is required")
    path = Path(path_value)
    if not path.is_absolute():
        raise ProvenanceError(f"{label} must be absolute")
    try:
        lexical = path.resolve(strict=True)
        info = path.lstat()
    except OSError as exc:
        raise ProvenanceError(f"{label} must be an existing regular file") from exc
    if path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ProvenanceError(f"{label} must be a unique regular file")
    try:
        lexical.relative_to(outside.resolve())
    except ValueError:
        pass
    else:
        raise ProvenanceError(f"{label} must be outside the workflow case")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise ProvenanceError(f"{label} cannot be opened safely") from exc
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ProvenanceError(f"{label} is not a unique regular file")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(fd)
        if (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_nlink,
        ) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_nlink,
        ):
            raise ProvenanceError(f"{label} changed while reading")
        data = b"".join(chunks)
        return data, _sha_bytes(data), lexical
    finally:
        os.close(fd)


def _require_object(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProvenanceError(f"{label} must be an object")
    return value


def _strict_keys(value: dict[str, Any], required: set[str], optional: set[str], label: str) -> None:
    missing = sorted(required - set(value))
    extra = sorted(set(value) - required - optional)
    if missing or extra:
        detail = []
        if missing:
            detail.append("missing " + ",".join(missing))
        if extra:
            detail.append("unknown " + ",".join(extra))
        raise ProvenanceError(f"{label}: " + "; ".join(detail))


def _under(path: Path, root: Path, label: str) -> None:
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ProvenanceError(f"{label} escapes the attempt") from exc


def _validate_result_and_ledger(
    *,
    root: Path,
    task_key: str,
    attempt_id: str,
    task: dict[str, Any],
    attempt: dict[str, Any],
    expected_result_sha256: str,
) -> tuple[dict[str, Any], list[dict[str, Any]], Path]:
    if task.get("agent") != "paper":
        raise ProvenanceError("provenance rejection is restricted to Paper")
    if task.get("status") != "running" or task.get("selected_attempt") is not None:
        raise ProvenanceError("Paper task must be unselected and running")
    if attempt.get("status") != "running":
        raise ProvenanceError("Paper attempt must be running")
    if attempt.get("paper_call_ledger_version") != PAPER_LEDGER_VERSION:
        raise ProvenanceError("Paper attempt must register ledger version 1")
    if attempt.get("paper_call_capture_version") is not None:
        raise ProvenanceError("capture-marked Paper attempts are outside this repair path")

    output_file = attempt.get("output_file")
    attempt_dir_value = attempt.get("attempt_dir")
    try:
        attempt_dir, output_path = SECURITY.validate_root_selected_attempt(
            root,
            task_key,
            attempt_id,
            attempt_dir_value,
            output_file,
            label="Paper provenance result",
        )
    except SECURITY.SecurityError as exc:
        raise ProvenanceError("Paper output path is not safely bound") from exc
    result_bytes, result_digest, result_path = _read_relative(root, output_file, "Paper result")
    if result_digest != expected_result_sha256:
        raise ProvenanceError("Paper result SHA-256 does not match the explicit expectation")
    registered_result_sha = attempt.get("result_sha256")
    if registered_result_sha is not None and registered_result_sha != result_digest:
        raise ProvenanceError("Paper state result SHA-256 does not match result bytes")
    _under(result_path, attempt_dir, "Paper result")
    result = _require_object(_strict_json(result_bytes, "Paper result"), "Paper result")
    if (
        result.get("task_key") != task_key
        or result.get("attempt_id") != attempt_id
        or result.get("status") != "completed"
    ):
        raise ProvenanceError("Paper result identity or completed status is invalid")
    if result.get("paper_call_ledger_version") != PAPER_LEDGER_VERSION:
        raise ProvenanceError("Paper result must declare ledger version 1")
    if result.get("paper_call_capture_version") is not None:
        raise ProvenanceError("capture-marked Paper results are outside this repair path")

    ledger_pointer = _require_object(result.get("call_ledger"), "Paper call_ledger")
    _strict_keys(ledger_pointer, {"result_file", "sha256"}, set(), "Paper call_ledger")
    ledger_relative = ledger_pointer.get("result_file")
    ledger_digest_expected = _validate_sha(ledger_pointer.get("sha256"), "Paper call_ledger.sha256")
    ledger_path_lexical = _safe_relative(root, ledger_relative, "Paper call_ledger.result_file")
    _under(ledger_path_lexical, attempt_dir, "Paper call_ledger")
    ledger_bytes, ledger_digest, ledger_path = _read_relative(root, ledger_relative, "Paper call_ledger")
    if ledger_digest != ledger_digest_expected:
        raise ProvenanceError("Paper call_ledger SHA-256 does not match bytes")
    ledger = _require_object(_strict_json(ledger_bytes, "Paper call_ledger"), "Paper call_ledger")
    _strict_keys(ledger, {"schema_version", "task_key", "attempt_id", "entries"}, set(), "Paper call_ledger")
    if (
        ledger.get("schema_version") != PAPER_LEDGER_SCHEMA
        or ledger.get("task_key") != task_key
        or ledger.get("attempt_id") != attempt_id
    ):
        raise ProvenanceError("Paper call_ledger identity is invalid")
    entries = ledger.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ProvenanceError("Paper call_ledger entries must be non-empty")

    logs = _require_object(result.get("logs"), "Paper logs")
    raw_logs = logs.get("raw")
    if raw_logs != [entry.get("raw_file") for entry in entries if isinstance(entry, dict)]:
        raise ProvenanceError("Paper logs.raw does not match ledger order")
    manifest = result.get("evidence_manifest")
    manifest_items = manifest if isinstance(manifest, list) else list(manifest.values()) if isinstance(manifest, dict) else None
    manifest_by_path: dict[str, str] = {}
    if manifest_items is None:
        raise ProvenanceError("Paper evidence_manifest is required")
    for item in manifest_items:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise ProvenanceError("Paper evidence_manifest item is invalid")
        digest = _validate_sha(item.get("sha256"), "Paper evidence_manifest.sha256")
        if item["path"] in manifest_by_path:
            raise ProvenanceError("Paper evidence_manifest path is duplicated")
        manifest_by_path[item["path"]] = digest
    if ledger_relative not in manifest_by_path or manifest_by_path[ledger_relative] != ledger_digest:
        raise ProvenanceError("Paper evidence_manifest does not bind call_ledger")

    records: list[dict[str, Any]] = []
    seen_raw: set[str] = set()
    seen_local: set[str] = set()
    for index, entry_value in enumerate(entries, 1):
        entry = _require_object(entry_value, f"Paper ledger entry {index}")
        _strict_keys(
            entry,
            {
                "ordinal", "local_call_id", "tool", "api", "raw_file",
                "raw_sha256", "request_sha256", "response_sha256", "status",
            },
            {"native_call_id"},
            f"Paper ledger entry {index}",
        )
        if entry.get("ordinal") != index:
            raise ProvenanceError("Paper ledger ordinals must be contiguous")
        tool = entry.get("tool")
        if tool not in TOOL_TO_API or entry.get("api") != TOOL_TO_API[tool]:
            raise ProvenanceError("Paper ledger tool/API binding is invalid")
        local_call_id = entry.get("local_call_id")
        if not isinstance(local_call_id, str) or not local_call_id or local_call_id in seen_local:
            raise ProvenanceError("Paper ledger local_call_id is invalid or duplicated")
        seen_local.add(local_call_id)
        if entry.get("status") not in {"success", "no_data", "error"}:
            raise ProvenanceError("Paper ledger status is invalid")
        for field in ("raw_sha256", "request_sha256", "response_sha256"):
            _validate_sha(entry.get(field), f"Paper ledger {field}")
        raw_relative = entry.get("raw_file")
        if not isinstance(raw_relative, str) or raw_relative in seen_raw:
            raise ProvenanceError("Paper ledger raw_file is invalid or duplicated")
        seen_raw.add(raw_relative)
        raw_path_lexical = _safe_relative(root, raw_relative, "Paper raw record")
        _under(raw_path_lexical, attempt_dir, "Paper raw record")
        raw_bytes, raw_digest, raw_path = _read_relative(root, raw_relative, "Paper raw record")
        if raw_digest != entry.get("raw_sha256"):
            raise ProvenanceError("Paper raw record SHA-256 does not match ledger")
        if manifest_by_path.get(raw_relative) != raw_digest:
            raise ProvenanceError("Paper evidence_manifest does not bind raw record")
        record = _require_object(_strict_json(raw_bytes, "Paper raw record"), "Paper raw record")
        _strict_keys(
            record,
            {
                "schema_version", "local_call_id", "ordinal", "tool", "api",
                "request", "response", "request_sha256", "response_sha256", "status",
            },
            {"native_call_id"},
            "Paper raw record",
        )
        if record.get("schema_version") != PAPER_RECORD_SCHEMA:
            raise ProvenanceError("Paper raw record schema is invalid")
        for field in ("local_call_id", "ordinal", "tool", "api", "status"):
            if record.get(field) != entry.get(field):
                raise ProvenanceError("Paper raw record is not bound to ledger")
        if "native_call_id" in entry or "native_call_id" in record:
            if record.get("native_call_id") != entry.get("native_call_id"):
                raise ProvenanceError("Paper native_call_id is not bound")
        if not isinstance(record.get("request"), dict):
            raise ProvenanceError("Paper raw request must be an object")
        if record.get("request_sha256") != _sha_json(record.get("request")):
            raise ProvenanceError("Paper raw request SHA-256 is not derived from request")
        if record.get("response_sha256") != _sha_json(record.get("response")):
            raise ProvenanceError("Paper raw response SHA-256 is not derived from response")
        if record.get("request_sha256") != entry.get("request_sha256") or record.get("response_sha256") != entry.get("response_sha256"):
            raise ProvenanceError("Paper raw hashes are not bound to ledger")
        record["_raw_path"] = raw_path
        records.append(record)
    return result, records, result_path


def _native_output_candidates(output: object) -> list[object]:
    values: list[object] = []
    if isinstance(output, dict):
        for key in ("structuredContent", "structured_content"):
            if key in output:
                values.append(output[key])
        if output.get("type") in {"json", "json_text"} and "value" in output:
            values.append(output["value"])
    blocks = output if isinstance(output, list) else []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        for key in ("structuredContent", "structured_content"):
            if key in block:
                values.append(block[key])
        text = block.get("text")
        if not isinstance(text, str):
            continue
        text = text.strip()
        if text:
            values.append(text)
            marker = "Output:"
            if marker in text:
                values.append(text.rsplit(marker, 1)[1].strip())
    return values


def _parse_native_json(output: object) -> tuple[Any | None, str | None, str]:
    """Return one unambiguous complete JSON value or a bounded failure class."""
    parsed: list[Any] = []
    saw_truncation = False
    for candidate in _native_output_candidates(output):
        if not isinstance(candidate, str):
            if isinstance(candidate, (dict, list)):
                parsed.append(candidate)
            continue
        if "truncat" in candidate.casefold() or "…" in candidate:
            saw_truncation = True
        try:
            value = _strict_json(candidate.encode("utf-8"), "native provider output")
        except ProvenanceError:
            continue
        if isinstance(value, (dict, list)):
            parsed.append(value)
    unique: dict[str, Any] = {_sha_json(value): value for value in parsed}
    if len(unique) != 1:
        return None, None, "truncated" if saw_truncation else "ambiguous" if unique else "invalid"
    digest, value = next(iter(unique.items()))
    return value, digest, "complete"


def _difference_paths(record: Any, native: Any, path: str = "$") -> list[dict[str, str]]:
    if type(record) is not type(native):
        return [{
            "path": path,
            "record_value_sha256": _sha_json(record),
            "native_value_sha256": _sha_json(native),
        }]
    if isinstance(record, dict):
        differences: list[dict[str, str]] = []
        for key in sorted(set(record) | set(native)):
            child = f"{path}/{key.replace('~', '~0').replace('/', '~1')}"
            if key not in record:
                differences.append({
                    "path": child,
                    "record_value_sha256": _sha_json({"missing": True}),
                    "native_value_sha256": _sha_json(native[key]),
                })
            elif key not in native:
                differences.append({
                    "path": child,
                    "record_value_sha256": _sha_json(record[key]),
                    "native_value_sha256": _sha_json({"missing": True}),
                })
            else:
                differences.extend(_difference_paths(record[key], native[key], child))
            if len(differences) >= 32:
                return differences[:32]
        return differences
    if isinstance(record, list):
        differences = []
        for index in range(max(len(record), len(native))):
            child = f"{path}/{index}"
            if index >= len(record):
                differences.append({
                    "path": child,
                    "record_value_sha256": _sha_json({"missing": True}),
                    "native_value_sha256": _sha_json(native[index]),
                })
            elif index >= len(native):
                differences.append({
                    "path": child,
                    "record_value_sha256": _sha_json(record[index]),
                    "native_value_sha256": _sha_json({"missing": True}),
                })
            else:
                differences.extend(_difference_paths(record[index], native[index], child))
            if len(differences) >= 32:
                return differences[:32]
        return differences
    if record == native:
        return []
    return [{
        "path": path,
        "record_value_sha256": _sha_json(record),
        "native_value_sha256": _sha_json(native),
    }]


def _parse_session(
    *,
    session_path: object,
    expected_native_sha256: str,
    state_root: Path,
    runtime_task_id: str,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    _validate_sha(expected_native_sha256, "native session SHA-256")
    data, digest, _resolved = _read_unique_absolute(session_path, "native session", outside=state_root)
    if digest != expected_native_sha256:
        raise ProvenanceError("native session SHA-256 does not match the explicit expectation")
    session_meta: list[dict[str, Any]] = []
    task_complete: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    outputs: dict[str, list[dict[str, Any]]] = {}
    for line_number, line in enumerate(data.splitlines(), 1):
        if not line.strip():
            raise ProvenanceError(f"native session line {line_number} is empty")
        record = _require_object(_strict_json(line, f"native session line {line_number}"), "native session record")
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if record.get("type") == "session_meta":
            session_meta.append(payload)
            continue
        if record.get("type") == "event_msg" and payload.get("type") == "task_complete":
            task_complete.append(payload)
            continue
        if record.get("type") != "response_item":
            continue
        payload_type = payload.get("type")
        if (
            payload_type == "function_call"
            and payload.get("namespace") == "mcp__aminer_mcp"
            and payload.get("name") in MCP_NAME_TO_TOOL
        ):
            call_id = payload.get("call_id")
            if not isinstance(call_id, str) or not call_id:
                raise ProvenanceError("native AMiner call has no call_id")
            if any(item.get("call_id") == call_id for item in calls):
                raise ProvenanceError("native AMiner call_id is duplicated")
            calls.append({
                "call_id": call_id,
                "tool": MCP_NAME_TO_TOOL[payload["name"]],
                "arguments": payload.get("arguments"),
            })
        elif payload_type == "function_call_output":
            call_id = payload.get("call_id")
            if isinstance(call_id, str) and call_id:
                outputs.setdefault(call_id, []).append(payload)
    if len(session_meta) != 1 or session_meta[0].get("id") != runtime_task_id:
        raise ProvenanceError("native session_meta id does not match runtime_task_id")
    if len(task_complete) != 1:
        raise ProvenanceError("native session must contain exactly one task_complete")
    return calls, outputs


def verify_paper_provenance(
    *,
    state_root: Path,
    state: dict[str, Any],
    task_key: str,
    attempt_id: str,
    runtime_task_id: str,
    runtime_generation: int,
    expected_result_sha256: str,
    native_session: str,
    expected_native_sha256: str,
) -> dict[str, Any]:
    """Validate one explicit old-ledger/native-session pair without writing files."""
    if not isinstance(task_key, str) or not task_key:
        raise ProvenanceError("task_key must be non-empty")
    if not isinstance(attempt_id, str) or not attempt_id:
        raise ProvenanceError("attempt_id must be non-empty")
    if not isinstance(runtime_task_id, str) or not runtime_task_id:
        raise ProvenanceError("runtime_task_id must be non-empty")
    if type(runtime_generation) is not int or runtime_generation < 1:
        raise ProvenanceError("runtime_generation must be positive")
    expected_result_sha256 = _validate_sha(expected_result_sha256, "result SHA-256")
    tasks = state.get("tasks")
    running = state.get("running_tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    if not isinstance(task, dict) or not isinstance(running, list):
        raise ProvenanceError("state tasks/running_tasks are invalid")
    attempts = task.get("attempts")
    matches = [
        (index, item) for index, item in enumerate(attempts if isinstance(attempts, list) else [])
        if isinstance(item, dict) and item.get("attempt_id") == attempt_id
    ]
    markers = [
        (index, item) for index, item in enumerate(running)
        if isinstance(item, dict)
        and item.get("task_key") == task_key
        and item.get("attempt_id") == attempt_id
    ]
    if len(matches) != 1 or len(markers) != 1:
        raise ProvenanceError("state must contain one exact Paper attempt and running marker")
    attempt_index, attempt = matches[0]
    marker_index, marker = markers[0]
    if marker.get("status") != "running" or marker.get("agent") != "paper":
        raise ProvenanceError("Paper running marker is invalid")
    if marker.get("runtime_task_id") != runtime_task_id or marker.get("runtime_generation") != runtime_generation:
        raise ProvenanceError("Paper running marker runtime identity does not match")
    if attempt.get("runtime_task_id") != runtime_task_id or attempt.get("runtime_generation") != runtime_generation:
        raise ProvenanceError("Paper attempt runtime identity does not match")
    for field in ("attempt_dir", "output_file", "input_files"):
        if marker.get(field) != attempt.get(field):
            raise ProvenanceError(f"Paper running marker {field} is not bound to attempt")

    result, records, _result_path = _validate_result_and_ledger(
        root=state_root,
        task_key=task_key,
        attempt_id=attempt_id,
        task=task,
        attempt=attempt,
        expected_result_sha256=expected_result_sha256,
    )
    native_calls, native_outputs = _parse_session(
        session_path=native_session,
        expected_native_sha256=expected_native_sha256,
        state_root=state_root,
        runtime_task_id=runtime_task_id,
    )
    if len(native_calls) != len(records):
        raise ProvenanceError("native AMiner call count does not match the Paper ledger")

    differing_calls: list[dict[str, Any]] = []
    for record, call in zip(records, native_calls, strict=True):
        if call["tool"] != record.get("tool"):
            raise ProvenanceError("native AMiner tool order does not match the Paper ledger")
        try:
            arguments = _strict_json(call["arguments"], "native AMiner arguments") if isinstance(call["arguments"], str) else call["arguments"]
        except ProvenanceError as exc:
            raise ProvenanceError("native AMiner arguments are not strict JSON") from exc
        if not isinstance(arguments, dict) or "capture" in arguments:
            raise ProvenanceError("native call is not an old-ledger business request")
        if _sha_json(arguments) != record.get("request_sha256"):
            raise ProvenanceError("native AMiner arguments do not bind to the Paper raw request")
        if "native_call_id" in record and record.get("native_call_id") != call["call_id"]:
            raise ProvenanceError("native_call_id does not bind to the explicit native session")
        output_items = native_outputs.get(call["call_id"], [])
        if len(output_items) != 1:
            raise ProvenanceError("native AMiner call must have exactly one output")
        native_value, native_digest, parse_status = _parse_native_json(output_items[0].get("output"))
        if parse_status == "truncated":
            continue
        if parse_status != "complete" or native_value is None or native_digest is None:
            raise ProvenanceError("native AMiner output is not one complete provider JSON")
        differences = _difference_paths(record.get("response"), native_value)
        if differences:
            differing_calls.append({
                "ordinal": record["ordinal"],
                "local_call_id": record["local_call_id"],
                "native_call_id": call["call_id"],
                "tool": record["tool"],
                "request_sha256": record["request_sha256"],
                "record_response_sha256": record["response_sha256"],
                "native_response_sha256": native_digest,
                "difference_paths": differences,
            })

    if not differing_calls:
        raise ProvenanceError(
            "native session has no complete, identity-matched provider JSON with a field/value difference"
        )
    return {
        "schema_version": PROVENANCE_REJECTION_SCHEMA,
        "reason_code": PROVENANCE_REASON,
        "task_key": task_key,
        "attempt_id": attempt_id,
        "runtime_task_id": runtime_task_id,
        "runtime_generation": runtime_generation,
        "result_sha256": expected_result_sha256,
        "native_session_sha256": _validate_sha(expected_native_sha256, "native session SHA-256"),
        "validated_call_count": len(records),
        "differing_calls": differing_calls,
    }
