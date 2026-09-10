#!/usr/bin/env python3
"""Atomically register one reply case-document attempt before its agent may write."""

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


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = (ROOT / "workspace").resolve()
UPDATER_PATH = ROOT / "scripts" / "update_workflow_state.py"
UPDATER_SPEC = importlib.util.spec_from_file_location("reply_case_document_updater", UPDATER_PATH)
assert UPDATER_SPEC and UPDATER_SPEC.loader
UPDATER = importlib.util.module_from_spec(UPDATER_SPEC)
UPDATER_SPEC.loader.exec_module(UPDATER)
SECURITY_PATH = ROOT / "scripts" / "reply_security.py"
SECURITY_SPEC = importlib.util.spec_from_file_location("reply_case_document_security", SECURITY_PATH)
assert SECURITY_SPEC and SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(SECURITY_SPEC)
SECURITY_SPEC.loader.exec_module(SECURITY)
WORKFLOW_VALIDATOR_PATH = ROOT / "scripts" / "validate_workflow_contract.py"
WORKFLOW_VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "reply_case_document_workflow_validator", WORKFLOW_VALIDATOR_PATH
)
assert WORKFLOW_VALIDATOR_SPEC and WORKFLOW_VALIDATOR_SPEC.loader
WORKFLOW_VALIDATOR = importlib.util.module_from_spec(WORKFLOW_VALIDATOR_SPEC)
WORKFLOW_VALIDATOR_SPEC.loader.exec_module(WORKFLOW_VALIDATOR)
FETCH_VALIDATOR_PATH = ROOT / ".agents/skills/fetch-document/scripts/validate_fetch_result.py"
FETCH_VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "reply_case_document_fetch_validator", FETCH_VALIDATOR_PATH
)
assert FETCH_VALIDATOR_SPEC and FETCH_VALIDATOR_SPEC.loader
FETCH_VALIDATOR = importlib.util.module_from_spec(FETCH_VALIDATOR_SPEC)
FETCH_VALIDATOR_SPEC.loader.exec_module(FETCH_VALIDATOR)

ATTEMPT_RE = re.compile(r"^attempt_\d{3}$")
CASE_DOCUMENT_TASK_RE = re.compile(r"^case-document:oa_\d{2}:[a-z][a-z0-9_]*$")
ROLE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _unique_attempt_indexes(attempts: object, attempt_id: object) -> list[int]:
    return [
        index for index, item in enumerate(attempts if isinstance(attempts, list) else [])
        if isinstance(item, dict) and item.get("attempt_id") == attempt_id
    ]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def json_pointer_token(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def read_state(value: Path, *, recover: bool = False) -> tuple[Path, dict]:
    raw = Path(value)
    if not raw.is_absolute() or raw.name != "workflow_state.json" or raw.is_symlink():
        raise ValueError("state must be a non-symlink workflow_state.json")
    try:
        relative = raw.relative_to(WORKSPACE)
    except ValueError as exc:
        raise ValueError("state must belong to this repository workspace/<case>") from exc
    if len(relative.parts) != 2 or ".." in relative.parts:
        raise ValueError("state must belong to this repository workspace/<case>")
    current = WORKSPACE
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise ValueError("state has an untrusted symlink")
    path = raw.resolve(strict=True)
    if path.parent.parent != WORKSPACE:
        raise ValueError("state must belong to this repository workspace/<case>")
    if not path.is_file():
        raise ValueError("state is unreadable")
    try:
        payload, _mode = (
            UPDATER.read_recovered_state(path)
            if recover else UPDATER.read_state_readonly(path)
        )
        state = json.loads(payload.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"state is unreadable: {exc}") from exc
    if not isinstance(state, dict):
        raise ValueError("state must be an object")
    return path, state


def preflight_state(state_path: Path) -> None:
    """Reject an invalid workspace before registering a new running attempt."""
    errors = WORKFLOW_VALIDATOR.validate_task_workspace(state_path.parent)
    if errors:
        raise ValueError(f"state preflight failed: {errors[0]}")


def resolve_regular_file(root: Path, relative: object, label: str) -> Path:
    if not isinstance(relative, str) or not relative:
        raise ValueError(f"{label} must be a non-empty task-relative path")
    path = Path(relative)
    if path.is_absolute():
        raise ValueError(f"{label} must be task-relative")
    candidate = root / path
    current = root
    for part in path.parts:
        current /= part
        if current.is_symlink():
            raise ValueError(f"{label} has an untrusted symlink")
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{label} escapes or is unreadable") from exc
    if not stat.S_ISREG(os.lstat(resolved).st_mode):
        raise ValueError(f"{label} must be a regular file")
    return resolved


def create_attempt_dir(root: Path, relative: str, created: list[Path] | None = None) -> Path:
    try:
        return SECURITY.make_directory(root, relative, exist_ok=False, created=created)
    except FileExistsError as exc:
        raise OSError("attempt_dir already exists") from exc


def attempt_context(
    state_path: Path, state: dict, notice_round: int, role: str, attempt_id: str
) -> dict:
    if type(notice_round) is not int or not 0 < notice_round < 100:
        raise ValueError("notice_round must be 01-99")
    if not ROLE_RE.fullmatch(role):
        raise ValueError("role is invalid")
    if not ATTEMPT_RE.fullmatch(attempt_id):
        raise ValueError("attempt_id must be attempt_NNN")
    revision = state.get("revision")
    if type(revision) is not int:
        raise ValueError("state revision must be an integer")
    round_id = f"oa_{notice_round:02d}_reply"
    rounds = state.get("reply_rounds")
    if not isinstance(rounds, dict) or not isinstance(rounds.get(round_id), dict):
        raise ValueError("reply round is not registered")
    round_state = rounds[round_id]
    if round_state.get("notice_round") != notice_round or round_state.get("status") != "input_ready":
        raise ValueError("case-document start requires input_ready round")
    manifest_rel = round_state.get("input_manifest_file")
    manifest = json.loads(resolve_regular_file(state_path.parent, manifest_rel, "input_manifest_file").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("reply_round_id") != round_id:
        raise ValueError("input manifest does not match reply round")
    if not FETCH_VALIDATOR.application_numbers_equal(
        manifest.get("application_number"), round_state.get("application_number")
    ):
        raise ValueError("input manifest application_number does not match reply round")
    manifest_sha = round_state.get("input_manifest_sha256")
    manifest_path = resolve_regular_file(state_path.parent, manifest_rel, "input_manifest_file")
    if not isinstance(manifest_sha, str) or not SHA256_RE.fullmatch(manifest_sha) or sha256_file(manifest_path) != manifest_sha:
        raise ValueError("input manifest hash mismatch")
    manifest_inputs = manifest.get("inputs")
    if not isinstance(manifest_inputs, list):
        raise ValueError("input manifest inputs must be an array")
    entries = [entry for entry in manifest_inputs if isinstance(entry, dict) and entry.get("role") == role]
    if len(entries) != 1:
        raise ValueError("role is absent or duplicated in input manifest")
    entry = entries[0]
    copy_rel = entry.get("copy_path")
    copy_sha = entry.get("copy_sha256")
    prefix = Path("reply_rounds") / round_id / "inputs" / role
    if not isinstance(copy_rel, str) or Path(copy_rel).parent != prefix or not isinstance(copy_sha, str) or not SHA256_RE.fullmatch(copy_sha):
        raise ValueError("manifest case-document input is invalid")
    source_copy = resolve_regular_file(state_path.parent, copy_rel, "source_copy_path")
    if sha256_file(source_copy) != copy_sha:
        raise ValueError("source_copy_sha256 mismatch")
    user_identity_assertion = None
    if "user_identity_assertion" in entry:
        if source_copy.suffix.casefold() != ".pdf":
            raise ValueError("user_identity_assertion requires a PDF source copy")
        try:
            user_identity_assertion = FETCH_VALIDATOR.bind_user_identity_assertion(
                entry.get("user_identity_assertion"),
                source_copy_path=copy_rel,
                source_copy_sha256=copy_sha,
                case_document_role=role,
                reply_round_id=round_id,
                application_number=manifest.get("application_number"),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"input manifest user_identity_assertion is invalid: {exc}") from exc
        if not FETCH_VALIDATOR.application_numbers_equal(
            manifest.get("application_number"), round_state.get("application_number")
        ):
            raise ValueError("input manifest application_number does not match reply round")
    selected = round_state.get("selected_case_documents")
    if selected is not None and not isinstance(selected, dict):
        raise ValueError("selected_case_documents must be an object")
    if isinstance(selected, dict) and role in selected:
        raise ValueError("case-document role is already selected")
    task_key = f"case-document:oa_{notice_round:02d}:{role}"
    attempt_dir = f"attempts/case_document_oa_{notice_round:02d}_{role}/{attempt_id}"
    return {
        "revision": revision,
        "round_id": round_id,
        "task_key": task_key,
        "attempt_dir": attempt_dir,
        "output_file": f"{attempt_dir}/result.json",
        "fulltext_output_file": f"{attempt_dir}/normalized.md",
        "candidate_file": f"{attempt_dir}/normalized.candidate.md",
        "input_file": copy_rel,
        "user_identity_assertion": user_identity_assertion,
    }


def start_attempt(state_value: Path, expected_revision: int, notice_round: int, role: str, attempt_id: str) -> dict:
    state_path, state = read_state(state_value, recover=True)
    preflight_state(state_path)
    context = attempt_context(state_path, state, notice_round, role, attempt_id)
    if context["revision"] != expected_revision:
        raise ValueError(f"expected revision {expected_revision}, found {context['revision']}")
    root = state_path.parent
    registered: dict[str, object] = {}
    created_relatives: list[Path] = []

    def build_operations(locked_state: dict) -> list[dict]:
        fresh = attempt_context(state_path, locked_state, notice_round, role, attempt_id)
        if fresh["revision"] != expected_revision:
            raise ValueError(f"expected revision {expected_revision}, found {fresh['revision']}")
        tasks = locked_state.get("tasks")
        running = locked_state.get("running_tasks")
        if not isinstance(tasks, dict) or not isinstance(running, list):
            raise ValueError("state tasks/running_tasks are invalid")
        task = tasks.get(fresh["task_key"])
        task_token = json_pointer_token(fresh["task_key"])
        attempt = {
            "attempt_id": attempt_id,
            "status": "running",
            "attempt_dir": fresh["attempt_dir"],
            "output_file": fresh["output_file"],
            "input_files": [fresh["input_file"]],
            "artifact_files": [],
        }
        if fresh.get("user_identity_assertion") is not None:
            attempt["user_identity_assertion"] = FETCH_VALIDATOR.bind_user_identity_assertion(
                fresh["user_identity_assertion"],
                source_copy_path=fresh["input_file"],
                source_copy_sha256=fresh["user_identity_assertion"]["source_copy_sha256"],
                case_document_role=role,
                reply_round_id=fresh["round_id"],
                application_number=fresh["user_identity_assertion"]["application_number"],
                task_key=fresh["task_key"],
                attempt_id=attempt_id,
                attempt_dir=fresh["attempt_dir"],
            )
        running_record = {
            "task_key": fresh["task_key"],
            "agent": "fetch",
            "attempt_id": attempt_id,
            "attempt_dir": fresh["attempt_dir"],
            "output_file": fresh["output_file"],
            "input_files": [fresh["input_file"]],
            "status": "running",
        }
        if fresh.get("user_identity_assertion") is not None:
            running_record["user_identity_assertion"] = attempt["user_identity_assertion"]
        if task is None:
            operations = [{
                "op": "add", "path": f"/tasks/{task_token}", "value": {
                    "agent": "fetch", "reply_round_id": fresh["round_id"], "status": "running", "attempts": [attempt],
                },
            }]
        else:
            if not isinstance(task, dict) or task.get("agent") != "fetch" or task.get("reply_round_id") != fresh["round_id"]:
                raise ValueError("existing case-document task is invalid")
            if task.get("selected_attempt") is not None or task.get("status") not in {"failed", "interrupted"}:
                raise ValueError("existing case-document task is not restartable")
            attempts = task.get("attempts")
            if not isinstance(attempts, list) or any(isinstance(item, dict) and item.get("attempt_id") == attempt_id for item in attempts):
                raise ValueError("attempt_id is duplicate or attempts are invalid")
            if any(not isinstance(item, dict) or item.get("status") not in {"failed", "interrupted"} for item in attempts):
                raise ValueError("existing case-document task has an unreconciled attempt")
            operations = [
                {"op": "add", "path": f"/tasks/{task_token}/attempts/-", "value": attempt},
                {"op": "replace", "path": f"/tasks/{task_token}/status", "value": "running"},
            ]
        if any(isinstance(item, dict) and item.get("task_key") == fresh["task_key"] for item in running):
            raise ValueError("case-document task already has a running marker")
        operations.append({"op": "add", "path": "/running_tasks/-", "value": running_record})
        create_attempt_dir(root, fresh["attempt_dir"], created_relatives)
        registered.update(fresh)
        if fresh.get("user_identity_assertion") is not None:
            # Return exactly the assertion recorded in the newly registered
            # attempt so the fetch agent cannot accidentally echo a
            # manifest-only provenance record.
            registered["user_identity_assertion"] = attempt["user_identity_assertion"]
        registered["attempt_dir_path"] = str(root / fresh["attempt_dir"])
        return operations

    committed = False
    try:
        revision = UPDATER.update_state_checked(state_path, expected_revision, build_operations)
        committed = True
    finally:
        if not committed:
            for relative in reversed(created_relatives):
                try:
                    SECURITY.remove_directory(root, relative, "attempt directory")
                except (OSError, SECURITY.SecurityError):
                    pass
    context = dict(registered)
    context["revision"] = revision
    return context


def mark_interrupted(state_path: Path, expected_revision: int, task_key: str, attempt_id: str) -> int:
    def build_operations(state: dict) -> list[dict]:
        task = state.get("tasks", {}).get(task_key) if isinstance(state.get("tasks"), dict) else None
        if (
            not CASE_DOCUMENT_TASK_RE.fullmatch(task_key)
            or not isinstance(task, dict)
            or task.get("agent") != "fetch"
            or task.get("selected_attempt") is not None
            or task.get("status") != "running"
        ):
            raise ValueError("registered running task is unavailable for interruption recovery")
        attempts = task.get("attempts")
        running = state.get("running_tasks")
        if not isinstance(attempts, list) or not isinstance(running, list):
            raise ValueError("registered running task is malformed")
        indexes = _unique_attempt_indexes(attempts, attempt_id)
        marker_indexes = [
            i for i, item in enumerate(running)
            if isinstance(item, dict) and item.get("task_key") == task_key
        ]
        if (
            len(indexes) != 1
            or attempts[indexes[0]].get("status") != "running"
            or len(marker_indexes) != 1
            or any(
                i != indexes[0] and isinstance(item, dict) and item.get("status") == "running"
                for i, item in enumerate(attempts)
            )
        ):
            raise ValueError("registered running attempt is unavailable for interruption recovery")
        attempt = attempts[indexes[0]]
        marker = running[marker_indexes[0]]
        if marker.get("attempt_id") != attempt_id or marker.get("status") != "running":
            raise ValueError("registered running marker is inconsistent")
        for field in ("agent", "attempt_dir", "output_file", "input_files"):
            if marker.get(field) != ("fetch" if field == "agent" else attempt.get(field)):
                raise ValueError("registered running marker is inconsistent")
        if any(
            field in record
            for record in (attempt, marker)
            for field in UPDATER.RUNTIME_BINDING_FIELDS
        ):
            raise ValueError("bound runtime must use update_workflow_state.py --terminalize-runtime")
        token = json_pointer_token(task_key)
        return [
            {"op": "replace", "path": f"/tasks/{token}/attempts/{indexes[0]}/status", "value": "interrupted"},
            {"op": "replace", "path": f"/tasks/{token}/status", "value": "interrupted"},
            {"op": "remove", "path": f"/running_tasks/{marker_indexes[0]}"},
        ]

    return UPDATER.update_state_checked(
        state_path,
        expected_revision,
        build_operations,
        _allow_unbound_prelaunch_interrupt=(task_key, attempt_id, "interrupted"),
    )


def verify_attempt(state_value: Path, notice_round: int, role: str, attempt_id: str) -> dict:
    state_path, state = read_state(state_value)
    context = attempt_context(state_path, state, notice_round, role, attempt_id)
    tasks = state.get("tasks")
    task = tasks.get(context["task_key"]) if isinstance(tasks, dict) else None
    if (
        not isinstance(task, dict)
        or task.get("agent") != "fetch"
        or task.get("reply_round_id") != context["round_id"]
        or task.get("status") != "running"
    ):
        raise ValueError("case-document agent is not registered as running")
    attempts = task.get("attempts")
    indexes = _unique_attempt_indexes(attempts, attempt_id)
    attempt = attempts[indexes[0]] if len(indexes) == 1 else None
    attempt_required = {
        "status": "running",
        "attempt_dir": context["attempt_dir"],
        "output_file": context["output_file"],
        "input_files": [context["input_file"]],
    }
    if not isinstance(attempt, dict) or any(attempt.get(key) != value for key, value in attempt_required.items()):
        raise ValueError("case-document attempt is not registered as running")
    if context.get("user_identity_assertion") is not None:
        expected_assertion = FETCH_VALIDATOR.bind_user_identity_assertion(
            context["user_identity_assertion"],
            source_copy_path=context["input_file"],
            source_copy_sha256=context["user_identity_assertion"]["source_copy_sha256"],
            case_document_role=role,
            reply_round_id=context["round_id"],
            application_number=context["user_identity_assertion"]["application_number"],
            task_key=context["task_key"],
            attempt_id=attempt_id,
            attempt_dir=context["attempt_dir"],
        )
        if attempt.get("user_identity_assertion") != expected_assertion:
            raise ValueError("case-document attempt user identity assertion is not registered")
    running = state.get("running_tasks")
    marker_indexes = [
        i for i, item in enumerate(running if isinstance(running, list) else [])
        if isinstance(item, dict)
        and item.get("task_key") == context["task_key"]
        and item.get("attempt_id") == attempt_id
    ]
    marker = running[marker_indexes[0]] if len(marker_indexes) == 1 else None
    marker_required = {**attempt_required, "agent": "fetch"}
    if not isinstance(marker, dict) or any(marker.get(key) != value for key, value in marker_required.items()):
        raise ValueError("case-document running marker is missing")
    if context.get("user_identity_assertion") is not None and marker.get("user_identity_assertion") != attempt.get("user_identity_assertion"):
        raise ValueError("case-document running marker user identity assertion is inconsistent")
    if context.get("user_identity_assertion") is not None:
        # The context returned to the fetch agent is the immutable attempt
        # binding, including task/attempt identifiers.
        context["user_identity_assertion"] = attempt["user_identity_assertion"]
    path = state_path.parent
    for part in Path(context["attempt_dir"]).parts:
        path /= part
        if path.is_symlink():
            raise ValueError("registered attempt_dir has an untrusted symlink")
    if not path.is_dir():
        raise ValueError("registered attempt_dir is unavailable")
    context["attempt_dir_path"] = str(path)
    return context


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--notice-round", required=True, type=int)
    parser.add_argument("--role", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--expected-revision", type=int)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true")
    mode.add_argument("--interrupt", action="store_true")
    args = parser.parse_args()
    try:
        if args.verify:
            if args.expected_revision is not None:
                raise ValueError("--verify does not accept --expected-revision")
            result = verify_attempt(args.state, args.notice_round, args.role, args.attempt_id)
        elif args.interrupt:
            if args.expected_revision is None:
                raise ValueError("--interrupt requires --expected-revision")
            result = verify_attempt(args.state, args.notice_round, args.role, args.attempt_id)
            if result["revision"] != args.expected_revision:
                raise ValueError(f"expected revision {args.expected_revision}, found {result['revision']}")
            result["revision"] = mark_interrupted(
                args.state, args.expected_revision, result["task_key"], args.attempt_id
            )
            result["status"] = "interrupted"
        else:
            if args.expected_revision is None:
                raise ValueError("--expected-revision is required to start an attempt")
            result = start_attempt(args.state, args.expected_revision, args.notice_round, args.role, args.attempt_id)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
