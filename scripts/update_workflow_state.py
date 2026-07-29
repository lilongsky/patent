#!/usr/bin/env python3
"""Atomically apply one restricted patch transaction to workflow_state.json."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = (ROOT / "workspace").resolve()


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


def update_state(state_path: Path, expected_revision: int, operations: object) -> int:
    lock_path = state_path.with_name(f".{state_path.name}.lock")
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        original = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(original, dict):
            raise ValueError("workflow state must be an object")
        revision = original.get("revision")
        if type(revision) is not int or revision != expected_revision:
            raise ValueError(f"expected revision {expected_revision}, found {revision!r}")

        apply_operations(original, operations)
        original["revision"] = revision + 1
        payload = (json.dumps(original, ensure_ascii=False, indent=2) + "\n").encode()
        mode = stat.S_IMODE(state_path.stat().st_mode)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=state_path.parent,
            prefix=f".{state_path.name}.",
            suffix=".tmp",
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, mode)
            os.replace(temporary, state_path)
        finally:
            temporary.unlink(missing_ok=True)
        return original["revision"]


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
        revision = update_state(args.state, args.expected_revision, operations)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"state": str(args.state), "revision": revision}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
