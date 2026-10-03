#!/usr/bin/env python3
"""Bind a completed, user-confirmed full review to an awaiting Reply checkpoint."""
from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _module(name: str):
    spec = importlib.util.spec_from_file_location("reply_full_review_" + name, ROOT / "scripts" / (name + ".py"))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SECURITY = _module("reply_security")
UPDATER = _module("update_workflow_state")


def _bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _claims_hash(value: object) -> str:
    return _digest(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())


def validate_frozen_handoff(root: Path, record: dict) -> list[str]:
    """Validate registered copies without relying on mutable source selections."""
    errors: list[str] = []
    if not isinstance(record, dict) or record.get("schema_version") != 1 or not record.get("user_confirmation"):
        return ["full-review handoff requires its checked version and user confirmation"]
    snapshots = {}
    for prefix in ("checkpoint", "source_state"):
        digest = record.get(prefix + "_sha256")
        path = record.get(prefix + "_snapshot_file")
        if path != f".reply-snapshots/{digest}.json":
            errors.append(f"full-review {prefix} snapshot is not content addressed")
            continue
        try:
            snapshot = SECURITY.read_path(SECURITY.lexical_path(root, path), "full-review " + prefix)
            if snapshot.digest != digest:
                errors.append(f"full-review {prefix} hash mismatch")
            payload = SECURITY.parse_json(snapshot, "full-review " + prefix)
            if not isinstance(payload, dict):
                raise ValueError("full-review snapshot must be an object")
            snapshots[prefix] = payload
            if prefix == "checkpoint" and payload.get("status") != "awaiting_full_review":
                errors.append("full-review checkpoint did not await full review")
        except (ValueError, OSError) as exc:
            errors.append(str(exc))
    inputs = record.get("inputs")
    if not isinstance(inputs, list) or not inputs:
        errors.append("full-review handoff has no frozen inputs")
    bindings = {}
    for item in inputs if isinstance(inputs, list) else []:
        try:
            if not isinstance(item, dict):
                raise ValueError("full-review input must be an object")
            if item["source_path"] in bindings:
                raise ValueError("full-review input source path is duplicated")
            bindings[item["source_path"]] = item
            source = SECURITY.read_path(SECURITY.lexical_path(root, item["copy_path"]), "full-review frozen input")
            round_id = snapshots.get("checkpoint", {}).get("notice_round")
            expected_copy = f"reply_rounds/oa_{round_id:02d}_reply/full_review_inputs/{source.digest}{Path(item['source_path']).suffix}" if type(round_id) is int else None
            if source.digest != item.get("sha256") or item["copy_path"] != expected_copy:
                errors.append("full-review frozen input hash/path mismatch")
        except (ValueError, OSError, KeyError, TypeError) as exc:
            errors.append(str(exc))
    source_state = snapshots.get("source_state", {})
    if source_state.get("contract_version") != 7 or source_state.get("running_tasks") or _module("workflow_v7").required_obligation_ids(source_state):
        errors.append("full-review frozen state is not a completed contract-7 obligation graph")
    roles = set()
    for task in source_state.get("tasks", {}).values():
        if not isinstance(task, dict) or task.get("reply_round_id") or task.get("agent") not in {"feature", "compare", "judge", "report"} or not task.get("selected_attempt"):
            continue
        matches = [a for a in task.get("attempts", []) if a.get("attempt_id") == task["selected_attempt"]]
        if len(matches) != 1:
            errors.append("full-review frozen selection is missing or ambiguous")
            continue
        attempt = matches[0]
        bound = bindings.get(attempt.get("output_file"), {})
        if task["agent"] == "compare" and not bound:
            continue
        if attempt.get("status") not in {"completed", "late_completed"} or bound.get("sha256") != attempt.get("result_sha256"):
            errors.append("full-review frozen selected output is not complete and hash bound")
        roles.add(task["agent"])
    if not {"feature", "judge", "report"}.issubset(roles):
        errors.append("full-review frozen graph lacks selected Feature/Judge/Report")
    info = next((item for item in inputs or [] if isinstance(item, dict) and item.get("kind") == "task_info" and item.get("source_path") == "task_info.json"), None)
    if info:
        try:
            payload = SECURITY.parse_json(SECURITY.read_path(root / info["copy_path"], "full-review task_info"), "full-review task_info")
            if _claims_hash(payload.get("claims")) != record.get("claims_sha256"):
                errors.append("full-review claims hash mismatch")
        except (ValueError, OSError, KeyError) as exc:
            errors.append(str(exc))
    else:
        errors.append("full-review handoff lacks its task_info")
    return errors


def resume(root: Path, round_id: str, expected_revision: int, *, source_root: Path, user_confirmation: str) -> dict:
    root, source_root = root.resolve(), source_root.resolve()
    if not isinstance(user_confirmation, str) or not user_confirmation.strip():
        raise ValueError("an explicit user confirmation for this full review is required")
    validator = _module("validate_reply_round")
    if validator.ROUND_RE.fullmatch(round_id or "") is None:
        raise ValueError("round_id must be oa_NN_reply")
    source_bytes, _mode = UPDATER.read_state_readonly(source_root / "workflow_state.json")
    source_state = json.loads(source_bytes)
    completion = _module("verify_case_completion").verify_case_completion(source_root)
    if not completion.get("valid"):
        raise ValueError("full-review completion contract is invalid")
    v7 = _module("workflow_v7")
    if source_state.get("contract_version") != 7 or v7.required_obligation_ids(source_state):
        raise ValueError("full review requires completed contract-7 obligations")
    io = v7.derive_role_io(source_root, source_state, "report", {})
    source_info_snapshot = SECURITY.read_path(source_root / "task_info.json", "full-review task_info")
    source_info = SECURITY.parse_json(source_info_snapshot, "full-review task_info")
    inputs = list(io["selected_inputs"])
    for task_key, task in source_state.get("tasks", {}).items():
        if task.get("agent") != "report" or not task.get("selected_attempt"):
            continue
        attempt = next(item for item in task["attempts"] if item["attempt_id"] == task["selected_attempt"])
        for name, kind in (("output_file", "report"), ("report_manifest_file", "report_manifest")):
            path = attempt.get(name) or (f"{attempt['attempt_dir']}/report.json" if kind == "report_manifest" else None)
            if path:
                snapshot = SECURITY.read_path(source_root / path, "full-review " + kind)
                inputs.append({"path": path, "sha256": snapshot.digest, "kind": kind})
    if not any(item.get("kind") == "report" for item in inputs):
        raise ValueError("full review has no completed selected Report")
    frozen_inputs = []
    for item in inputs:
        snapshot = SECURITY.read_path(SECURITY.lexical_path(source_root, item["path"]), "full-review input")
        if snapshot.digest != item["sha256"]:
            raise ValueError("full-review input changed")
        destination = f"reply_rounds/{round_id}/full_review_inputs/{snapshot.digest}{snapshot.path.suffix}"
        frozen_inputs.append((snapshot, {"kind": item["kind"], "source_path": item["path"], "copy_path": destination, "sha256": snapshot.digest}))
    if UPDATER.read_state_readonly(source_root / "workflow_state.json")[0] != source_bytes:
        raise ValueError("full-review state changed during validation")
    info: dict = {}
    def operations(state: dict):
        round_state = state.get("reply_rounds", {}).get(round_id)
        if not isinstance(round_state, dict) or round_state.get("status") != "awaiting_full_review":
            raise ValueError("Reply must be at awaiting_full_review")
        if state.get("running_tasks"):
            raise ValueError("full-review handoff requires no active tasks")
        if round_state.get("full_review_handoff"):
            raise ValueError("this checkpoint already has a full-review handoff")
        errors: list[str] = []
        validator.validate_reply_rounds(root, state, errors)
        if errors:
            raise ValueError("Reply checkpoint contract is invalid: " + "; ".join(errors))
        builder = _module("build_reply_task_info")
        role, pointer, _path, _sha, text = builder._selected_claim_source(root, state, round_id)
        claims = builder.BUILDER.extract_claims(text)
        if _claims_hash(source_info.get("claims")) != _claims_hash(claims):
            raise ValueError("full review does not use the same authoritative Reply claims")
        identities = [source_info.get("application_number"), source_state.get("task_id"), source_info.get("task_id")]
        target = source_state.get("target_patent", {})
        identities.append(target.get("application_number"))
        target_path = target.get("selected_result_file")
        if isinstance(target_path, str):
            target_result = SECURITY.parse_json(SECURITY.read_path(SECURITY.lexical_path(source_root, target_path), "full-review selected target"), "full-review selected target")
            identities.append(target_result.get("application_number"))
        if not any(validator.application_numbers_equal(value, round_state.get("application_number")) for value in identities if value):
            raise ValueError("full review belongs to a different application")
        checkpoint = _bytes(round_state)
        checkpoint_sha = _digest(checkpoint)
        source_sha = _digest(source_bytes)
        previous = {}
        for key, task in state.get("tasks", {}).items():
            if task.get("reply_round_id") != round_id or not task.get("selected_attempt") or str(key).startswith("case-document:"):
                continue
            matches = [a for a in task.get("attempts", []) if a.get("attempt_id") == task["selected_attempt"]]
            if len(matches) != 1:
                raise ValueError("full-review prior task selection is ambiguous")
            attempt = matches[0]
            if attempt.get("status") not in {"completed", "late_completed"} or SECURITY.read_path(root / attempt["output_file"], "prior Reply output").digest != attempt.get("result_sha256"):
                raise ValueError("full-review prior task selection is not complete and hash bound")
            previous[key] = {field: attempt[field] for field in ("attempt_id", "result_sha256", "output_file", "attempt_dir")}
        record = {
            "schema_version": 1, "user_confirmation": user_confirmation.strip(),
            "source_workspace": str(source_root), "claims_sha256": _claims_hash(claims),
            "claims_source": {"role": role, **copy.deepcopy(pointer)},
            "checkpoint_snapshot_file": f".reply-snapshots/{checkpoint_sha}.json", "checkpoint_sha256": checkpoint_sha,
            "source_state_snapshot_file": f".reply-snapshots/{source_sha}.json", "source_state_sha256": source_sha,
            "prior_task_selections": previous, "inputs": [item for _snapshot, item in frozen_inputs],
        }
        info.update(record=record, checkpoint=checkpoint)
        base = f"/reply_rounds/{round_id}"
        result = [{"op": "add", "path": base + "/full_review_handoff", "value": record}, {"op": "replace", "path": base + "/status", "value": "input_ready"}]
        for field in ("selected_amendment_review", "selected_reply_precheck", "selected_reply_review", "selected_reply", "selected_evidence_recheck", "oa_task_info_file", "oa_task_info_sha256", "oa_task_info_snapshot_file"):
            if field in round_state:
                result.append({"op": "remove", "path": base + "/" + field})
        return result
    def install():
        # The target transaction already holds its directory lock.  Opening a
        # second shared lock for an in-place review would wait on our own lock.
        # Its committed state was checked before entry and remains protected by
        # this exclusive lock; compare the exact current bytes without relocking.
        current_source = (
            SECURITY.read_path(source_root / "workflow_state.json", "locked full-review state").data
            if source_root == root
            else UPDATER.read_state_readonly(source_root / "workflow_state.json")[0]
        )
        if current_source != source_bytes:
            raise ValueError("full-review state changed before handoff commit")
        for snapshot, item in frozen_inputs:
            SECURITY.verify(snapshot, "full-review input")
            SECURITY.install_bytes(root / item["copy_path"], snapshot.data, allow_existing_same=True, label="full-review input")
        SECURITY.install_bytes(root / info["record"]["checkpoint_snapshot_file"], info["checkpoint"], allow_existing_same=True, label="Reply checkpoint")
        SECURITY.install_bytes(root / info["record"]["source_state_snapshot_file"], source_bytes, allow_existing_same=True, label="full-review state")
    revision = UPDATER.update_state_checked(root / "workflow_state.json", expected_revision, operations, before_replace=install)
    return {"status": "input_ready", "revision": revision, "reply_round_id": round_id, "full_review_handoff": info["record"]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--round-id", required=True)
    parser.add_argument("--expected-revision", required=True, type=int)
    parser.add_argument("--full-review-workspace", required=True, type=Path)
    parser.add_argument("--user-confirmation", required=True)
    args = parser.parse_args()
    try:
        if not args.workspace_root.is_absolute() or not args.full_review_workspace.is_absolute():
            raise ValueError("both workspaces must be absolute exact paths")
        result = resume(args.workspace_root, args.round_id, args.expected_revision, source_root=args.full_review_workspace, user_confirmation=args.user_confirmation)
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "rejected", "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
