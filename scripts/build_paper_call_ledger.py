#!/usr/bin/env python3
"""Build a Paper AMiner ledger from service-issued capture receipts.

The receipt manifest is an explicit list collected from the AMiner MCP
responses.  This helper never searches an attempt directory and never
rewrites a receipt, an existing ledger, or a result file.  It only reads the
listed receipts/raw records and publishes a ledger plus a small derived
summary through the repository's immutable writer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any, Mapping


ROOT = Path(__file__).resolve().parents[1]
MCP_ROOT = ROOT / "mcp_servers_mac"
if str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))

from mcp_workspace import WorkspaceError, atomic_write_text  # noqa: E402


LEDGER_SCHEMA = "paper-aminer-call-ledger-v1"
RECORD_SCHEMA = "paper-aminer-call-record-v1"
RECEIPT_SCHEMA = "paper-aminer-call-receipt-v1"
RECEIPT_MANIFEST_SCHEMA = "paper-aminer-receipt-manifest-v1"
SUMMARY_SCHEMA = "paper-aminer-call-summary-v1"
STATUSES = {"success", "no_data", "error"}
TOOL_TO_API = {
    "mcp__aminer_mcp__search_papers": "paper_qa_search",
    "mcp__aminer_mcp__search_papers_pro": "paper_search_pro",
    "mcp__aminer_mcp__search_papers_by_title": "paper_search_free",
    "mcp__aminer_mcp__get_paper_info": "paper_info",
}
API_KEYS = set(TOOL_TO_API.values()) | {"paper_detail"}
HASH_FIELDS = {"raw_sha256", "request_sha256", "response_sha256"}
RECEIPT_FIELDS = {
    "schema_version",
    "task_key",
    "attempt_id",
    "ordinal",
    "local_call_id",
    "tool",
    "api",
    "status",
    "raw_file",
    "raw_sha256",
    "request_sha256",
    "response_sha256",
}
RECEIPT_OPTIONAL_FIELDS = {"error"}
RECORD_FIELDS = {
    "schema_version",
    "local_call_id",
    "ordinal",
    "tool",
    "api",
    "request",
    "response",
    "request_sha256",
    "response_sha256",
    "status",
}
RECORD_OPTIONAL_FIELDS = {"native_call_id"}


class BuildError(ValueError):
    """The explicit receipt set is invalid or an output would be replaced."""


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


def _read_json(path: Path, label: str) -> tuple[bytes, Any]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise BuildError(f"{label} cannot be read") from exc
    try:
        return raw, json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BuildError(f"{label} is not valid JSON") from exc


def _absolute_directory(value: str, label: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise BuildError(f"{label} is required")
    path = Path(value)
    if not path.is_absolute():
        raise BuildError(f"{label} must be absolute")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise BuildError(f"{label} must exist") from exc
    if not resolved.is_dir():
        raise BuildError(f"{label} must be a directory")
    return resolved


def _absolute_file(value: str, label: str, *, must_exist: bool) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise BuildError(f"{label} is required")
    path = Path(value)
    if not path.is_absolute():
        raise BuildError(f"{label} must be absolute")
    if must_exist:
        try:
            info = path.lstat()
            resolved = path.resolve(strict=True)
        except OSError as exc:
            raise BuildError(f"{label} must be an existing regular file") from exc
        if path.is_symlink() or not stat.S_ISREG(info.st_mode) or not resolved.is_file():
            raise BuildError(f"{label} must be an existing regular file")
        return resolved
    if os.path.lexists(path):
        raise BuildError(f"{label} already exists")
    try:
        parent = path.parent.resolve(strict=True)
    except OSError as exc:
        raise BuildError(f"{label} parent must exist") from exc
    if not parent.is_dir():
        raise BuildError(f"{label} parent must be a directory")
    return parent / path.name


def _inside(path: Path, root: Path, label: str) -> Path:
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise BuildError(f"{label} must stay inside the registered attempt") from exc
    return path


def _strict_keys(value: Mapping[str, Any], required: set[str], optional: set[str], label: str) -> None:
    keys = set(value)
    missing = sorted(required - keys)
    extra = sorted(keys - required - optional)
    if missing:
        raise BuildError(f"{label} is missing fields: {', '.join(missing)}")
    if extra:
        raise BuildError(f"{label} has unknown fields: {', '.join(extra)}")


def _receipt_manifest(value: Any, label: str) -> list[dict[str, Any]]:
    if not isinstance(value, dict):
        raise BuildError(f"{label} must be an object")
    _strict_keys(
        value,
        {"schema_version", "task_key", "attempt_id", "receipts"},
        set(),
        label,
    )
    if value.get("schema_version") != RECEIPT_MANIFEST_SCHEMA:
        raise BuildError(f"{label}.schema_version is invalid")
    receipts = value.get("receipts")
    if not isinstance(receipts, list):
        raise BuildError(f"{label}.receipts must be an array")
    if not all(isinstance(item, dict) for item in receipts):
        raise BuildError(f"{label}.receipts must contain objects")
    return receipts


def _validate_receipt(
    receipt: Mapping[str, Any],
    *,
    index: int,
    task_key: str,
    attempt_id: str,
    workspace_root: Path,
    attempt_dir: Path,
) -> tuple[dict[str, Any], str]:
    label = f"receipt[{index}]"
    _strict_keys(receipt, RECEIPT_FIELDS, RECEIPT_OPTIONAL_FIELDS, label)
    if receipt.get("schema_version") != RECEIPT_SCHEMA:
        raise BuildError(f"{label}.schema_version is invalid")
    if receipt.get("task_key") != task_key:
        raise BuildError(f"{label}.task_key does not match the requested task")
    if receipt.get("attempt_id") != attempt_id:
        raise BuildError(f"{label}.attempt_id does not match the requested attempt")
    ordinal = receipt.get("ordinal")
    if type(ordinal) is not int or ordinal < 1:
        raise BuildError(f"{label}.ordinal must be a positive integer")
    local_call_id = receipt.get("local_call_id")
    if not isinstance(local_call_id, str) or not local_call_id:
        raise BuildError(f"{label}.local_call_id must be non-empty")
    tool = receipt.get("tool")
    if tool not in TOOL_TO_API:
        raise BuildError(f"{label}.tool is not an allowed AMiner tool")
    if receipt.get("api") != TOOL_TO_API[tool]:
        raise BuildError(f"{label}.api does not match tool")
    if receipt.get("status") not in STATUSES:
        raise BuildError(f"{label}.status is invalid")
    for field in HASH_FIELDS:
        digest = receipt.get(field)
        if not isinstance(digest, str) or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise BuildError(f"{label}.{field} must be a lowercase SHA-256")

    raw_relative = receipt.get("raw_file")
    if not isinstance(raw_relative, str) or not raw_relative or Path(raw_relative).is_absolute():
        raise BuildError(f"{label}.raw_file must be a workspace-relative path")
    raw_candidate = workspace_root / raw_relative
    try:
        raw_candidate_info = raw_candidate.lstat()
    except OSError as exc:
        raise BuildError(f"{label}.raw_file must exist") from exc
    if raw_candidate.is_symlink() or not stat.S_ISREG(raw_candidate_info.st_mode):
        raise BuildError(f"{label}.raw_file must be a regular non-symlink file")
    raw_path = raw_candidate.resolve(strict=False)
    _inside(raw_path, attempt_dir, f"{label}.raw_file")
    try:
        info = raw_path.lstat()
    except OSError as exc:
        raise BuildError(f"{label}.raw_file must exist") from exc
    if raw_path.is_symlink() or not stat.S_ISREG(info.st_mode):
        raise BuildError(f"{label}.raw_file must be a regular non-symlink file")
    raw_bytes, record_value = _read_json(raw_path, f"{label}.raw_file")
    if _sha_bytes(raw_bytes) != receipt["raw_sha256"]:
        raise BuildError(f"{label}.raw_sha256 does not match raw record bytes")
    if not isinstance(record_value, dict):
        raise BuildError(f"{label}.raw_file must contain an object")
    _strict_keys(record_value, RECORD_FIELDS, RECORD_OPTIONAL_FIELDS, f"{label}.raw_file")
    record = dict(record_value)
    if record.get("schema_version") != RECORD_SCHEMA:
        raise BuildError(f"{label}.raw_file schema_version is invalid")
    if not isinstance(record.get("request"), dict):
        raise BuildError(f"{label}.raw_file request must be an object")
    for field in ("local_call_id", "ordinal", "tool", "api", "status"):
        if record.get(field) != receipt.get(field):
            raise BuildError(f"{label}.raw_file {field} is not bound to receipt")
    if record.get("request_sha256") != _sha_json(record.get("request")):
        raise BuildError(f"{label}.raw_file request_sha256 is not derived from request")
    if record.get("response_sha256") != _sha_json(record.get("response")):
        raise BuildError(f"{label}.raw_file response_sha256 is not derived from response")
    for field in ("request_sha256", "response_sha256"):
        if record.get(field) != receipt.get(field):
            raise BuildError(f"{label}.{field} is not bound to raw record")
    return record, raw_relative


def build(
    *,
    workspace_root: str,
    attempt_dir: str,
    task_key: str,
    attempt_id: str,
    receipts_file: str,
    ledger_file: str,
    summary_file: str,
) -> dict[str, Any]:
    root = _absolute_directory(workspace_root, "workspace_root")
    attempt = _absolute_directory(attempt_dir, "attempt_dir")
    _inside(attempt, root, "attempt_dir")
    receipt_path = _absolute_file(receipts_file, "receipts_file", must_exist=True)
    _inside(receipt_path, attempt, "receipts_file")
    ledger_path = _absolute_file(ledger_file, "ledger_file", must_exist=False)
    _inside(ledger_path, attempt, "ledger_file")
    summary_path = _absolute_file(summary_file, "summary_file", must_exist=False)
    _inside(summary_path, attempt, "summary_file")
    if not isinstance(task_key, str) or not task_key:
        raise BuildError("task_key is required")
    if not isinstance(attempt_id, str) or not attempt_id:
        raise BuildError("attempt_id is required")

    receipt_bytes, receipt_value = _read_json(receipt_path, "receipts_file")
    receipts = _receipt_manifest(receipt_value, "receipts_file")
    if receipt_value["task_key"] != task_key or receipt_value["attempt_id"] != attempt_id:
        raise BuildError("receipts_file identity does not match requested task/attempt")

    entries: list[dict[str, Any]] = []
    raw_paths: list[str] = []
    api_calls = {key: 0 for key in sorted(API_KEYS)}
    ordinals: list[int] = []
    local_ids: list[str] = []
    for index, receipt in enumerate(receipts, 1):
        record, raw_relative = _validate_receipt(
            receipt,
            index=index,
            task_key=task_key,
            attempt_id=attempt_id,
            workspace_root=root,
            attempt_dir=attempt,
        )
        ordinal = receipt["ordinal"]
        local_call_id = receipt["local_call_id"]
        if ordinal in ordinals:
            raise BuildError(f"receipt[{index}].ordinal is duplicated")
        if local_call_id in local_ids:
            raise BuildError(f"receipt[{index}].local_call_id is duplicated")
        if raw_relative in raw_paths:
            raise BuildError(f"receipt[{index}].raw_file is duplicated")
        ordinals.append(ordinal)
        local_ids.append(local_call_id)
        raw_paths.append(raw_relative)
        api = record["api"]
        if api not in api_calls:
            raise BuildError(f"receipt[{index}].api is not supported")
        api_calls[api] += 1
        entry = {
            "ordinal": record["ordinal"],
            "local_call_id": record["local_call_id"],
            "tool": record["tool"],
            "api": record["api"],
            "raw_file": raw_relative,
            "raw_sha256": receipt["raw_sha256"],
            "request_sha256": record["request_sha256"],
            "response_sha256": record["response_sha256"],
            "status": record["status"],
        }
        if "native_call_id" in record:
            entry["native_call_id"] = record["native_call_id"]
        entries.append(entry)

    if ordinals != list(range(1, len(entries) + 1)):
        raise BuildError("receipt ordinals must be contiguous and listed in execution order")
    ledger = {
        "schema_version": LEDGER_SCHEMA,
        "task_key": task_key,
        "attempt_id": attempt_id,
        "entries": entries,
    }
    ledger_text = json.dumps(ledger, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    atomic_write_text(ledger_path, ledger_text, prefix=".paper-ledger-")
    ledger_bytes = ledger_text.encode("utf-8")
    summary = {
        "schema_version": SUMMARY_SCHEMA,
        "task_key": task_key,
        "attempt_id": attempt_id,
        "receipts_file": {
            "result_file": str(receipt_path.relative_to(root)),
            "sha256": _sha_bytes(receipt_bytes),
        },
        "call_ledger": {
            "result_file": str(ledger_path.relative_to(root)),
            "sha256": _sha_bytes(ledger_bytes),
        },
        "logs": {"raw": raw_paths},
        "api_calls": api_calls,
    }
    summary_text = json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    atomic_write_text(summary_path, summary_text, prefix=".paper-ledger-summary-")
    return {
        "schema_version": SUMMARY_SCHEMA,
        "summary_file": str(summary_path.relative_to(root)),
        "summary_sha256": _sha_bytes(summary_text.encode("utf-8")),
        **summary,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("workspace-root", "attempt-dir", "task-key", "attempt-id", "receipts-file", "ledger-file", "summary-file"):
        parser.add_argument(f"--{name}", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        output = build(
            workspace_root=args.workspace_root,
            attempt_dir=args.attempt_dir,
            task_key=args.task_key,
            attempt_id=args.attempt_id,
            receipts_file=args.receipts_file,
            ledger_file=args.ledger_file,
            summary_file=args.summary_file,
        )
    except (BuildError, WorkspaceError, OSError, ValueError) as exc:
        print(f"paper call ledger build failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(output, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
